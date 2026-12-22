"""Oraculo 2 (spec tronco seccion 5.2): seis choques acoplados, A (ramas sueltas) vs B (tronco).

Lo que este archivo falsa, choque por choque, es la columna "Condicion de falsacion de B"
del spec. Ademas:

- **Reproducibilidad byte a byte:** dos corridas en el mismo proceso y una en un proceso
  aparte con otro ``PYTHONHASHSEED`` producen el mismo SHA-256 del JSON canonico.
- **B no esta escrito a mano:** si el tronco se "ciega" (todas las leyes en ``PASSED``),
  B colapsa exactamente a A. El resultado de B sale de los veredictos, no del arnes.
- **SHOCK-6:** cero excepciones, cero ``0.0`` fabricados -- tambien adentro del estado
  (toda celda con su ``has_*`` apagado queda ``NaN`` / ``None``).
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytest

from src.excess_obsolete import DEAD, EXCESS, SkuStock, classify_sku
from src.simworld import coupled_shocks as cs

WT = Path(__file__).resolve().parents[1]
UNEVALUABLE_AT_LEVEL0 = ("L1_MASA_FISICA", "L3_ESPACIO_M3", "L5_COLAS_BYPASS", "L6_CAJA_SEMANAL",
                         "L7_INCENTIVOS_AUTORIDAD")


@pytest.fixture(scope="module")
def results() -> dict[str, cs.ShockResult]:
    return {r.shock_id: r for r in cs.run_all(cs.SEED)}


def _fill(r: cs.RunnerResult) -> Decimal:
    return Decimal(r.fill_rate)


def test_seed_is_the_spec_seed():
    assert cs.SEED == 20261123


def test_six_shocks_run_and_every_dossier_has_the_seven_laws_in_order(results):
    assert sorted(results) == [f"SHOCK-{i}" for i in range(1, 7)]
    for r in results.values():
        assert tuple(w.law_id for w in r.laws) == (
            "L1_MASA_FISICA", "L2_TIEMPO_COBERTURA", "L3_ESPACIO_M3", "L4_ABSORCION_ENTROPIA",
            "L5_COLAS_BYPASS", "L6_CAJA_SEMANAL", "L7_INCENTIVOS_AUTORIDAD",
        ), r.shock_id
        assert len(r.sha256_inputs) == 64
        for w in r.laws:
            if w.status == "NOT_EVALUABLE":
                assert w.metric_value is None and w.missing_columns and w.risk_if_skipped.strip(), (r.shock_id, w)
            else:
                assert w.metric_value is not None, (r.shock_id, w)


def test_runner_b_never_worse_than_runner_a_on_physical_total_cost(results):
    for sid in ("SHOCK-1", "SHOCK-2", "SHOCK-3", "SHOCK-4", "SHOCK-5"):
        r = results[sid]
        assert r.runner_b.total_cost_e6 <= r.runner_a.total_cost_e6, sid
        assert sum(v for _, v in r.runner_a.components_e6) == r.runner_a.total_cost_e6
        assert sum(v for _, v in r.runner_b.components_e6) == r.runner_b.total_cost_e6
        if r.runner_a.fill_rate is not None:
            assert _fill(r.runner_b) >= _fill(r.runner_a), sid


# ------------------------------------------------------------------------- SHOCK-1


def test_shock1_runner_a_accepts_and_pays_overflow_spoilage_and_cash_breach(results):
    a = results["SHOCK-1"].runner_a
    assert "acepta" in a.decision
    assert a.component("overflow_3pl") > 0
    assert int(a.extra("spoiled_units")) > 0 and a.component("spoilage_disposal") > 0
    assert a.component("cash_breach") > 0 and int(a.extra("cash_breach_weeks")) >= 1


def test_shock1_trunk_vetoes_via_l3_l4_l6_and_b_is_strictly_cheaper(results):
    r = results["SHOCK-1"]
    for law in ("L3_ESPACIO_M3", "L4_ABSORCION_ENTROPIA", "L6_CAJA_SEMANAL"):
        assert r.law(law).status == "VIOLATIONS", law
    assert Decimal(r.law("L3_ESPACIO_M3").metric_value) > Decimal(1000)        # 880 + 252 m3 > 1000
    assert Decimal(r.law("L6_CAJA_SEMANAL").metric_value) > Decimal(8000)      # USD 15.120 > tope 8.000
    assert r.ev("independent_perishables_verdict") == "moq_forces_spoilage"
    b = r.runner_b
    assert "escalona" in b.decision
    assert b.total_cost_e6 < r.runner_a.total_cost_e6
    # Aun si el proveedor rechaza el blanket y B paga lista, B sigue siendo mas barato.
    assert int(b.extra("conservative_no_discount_total_e6")) < r.runner_a.total_cost_e6
    assert b.component("overflow_3pl") == 0 and b.component("spoilage_disposal") == 0
    assert b.component("cash_breach") == 0
    # La contrapropuesta de B paso por el tronco y limpia las tres leyes.
    assert (r.ev("staggered_L3"), r.ev("staggered_L4"), r.ev("staggered_L6")) == ("PASSED",) * 3
    assert r.ev("physical_pr1_recommended") == "trunk:staggered_blanket_po"


# ------------------------------------------------------------------------- SHOCK-2


def test_shock2_l2_catches_promo_coverage_gap_before_launch(results):
    r = results["SHOCK-2"]
    l2 = r.law("L2_TIEMPO_COBERTURA")
    assert l2.status == "VIOLATIONS"
    assert Decimal(l2.metric_value) == Decimal(38)
    assert Decimal(l2.metric_value) - Decimal(r.ev("runway_days_base")) == Decimal(23)  # el hueco (38 - 15) d
    assert r.ev("trunk_promo_coverage_failed") == "True"
    assert Decimal(r.ev("trunk_gap_min_viable_delay_days")) > 0
    assert int(r.ev("b_promo_start_week")) == 6


def test_shock2_b_has_higher_fill_and_lower_shortage(results):
    r = results["SHOCK-2"]
    assert _fill(r.runner_b) > _fill(r.runner_a)
    assert r.runner_b.component("shortage") < r.runner_a.component("shortage")
    assert r.runner_b.total_cost_e6 < r.runner_a.total_cost_e6


# ------------------------------------------------------------------------- SHOCK-3


def test_shock3_l1_triggers_book_bias_correction_and_beats_blind(results):
    r = results["SHOCK-3"]
    assert r.law("L1_MASA_FISICA").status == "VIOLATIONS"
    assert int(r.ev("l1_triggers")) == int(r.ev("l1_calls")) > 0
    assert r.runner_b.total_cost_e6 < r.runner_a.total_cost_e6
    won, total = (int(x) for x in r.ev("win_rate_vs_blind").split("/"))
    assert won / total >= 0.5


# ------------------------------------------------------------------------- SHOCK-4


def test_shock4_l5_critical_zone_and_b_avoids_demurrage_and_workarounds(results):
    r = results["SHOCK-4"]
    l5 = r.law("L5_COLAS_BYPASS")
    assert l5.status == "VIOLATIONS"
    assert Decimal(l5.metric_value) >= Decimal("0.85") - Decimal("1e-12")
    assert r.ev("regimen_consolidated") in ("critico", "supercritico")
    assert r.ev("regimen_spread") == "subcritico"
    a, b = r.runner_a, r.runner_b
    assert b.component("freight") > a.component("freight")  # A si ahorra flete...
    assert b.component("dock_wait") < a.component("dock_wait")  # ...y lo paga en muelle
    assert b.component("workaround_penalty") < a.component("workaround_penalty")
    assert b.total_cost_e6 < a.total_cost_e6


# ------------------------------------------------------------------------- SHOCK-5


def test_shock5_b_respects_cap_every_week_and_loses_less_margin(results):
    r = results["SHOCK-5"]
    assert r.law("L6_CAJA_SEMANAL").status == "VIOLATIONS"
    a, b = r.runner_a, r.runner_b
    for runner in (a, b):
        assert int(runner.extra("weeks_over_cap")) == 0
        assert int(runner.extra("max_over_cap_e6")) <= 0
        assert int(runner.extra("max_week_outflow_e6")) <= int(r.ev("cash_cap_cut_e6"))
    assert b.component("margin_lost") < a.component("margin_lost")
    assert b.extra("deferred_by_cost_at_risk")
    assert int(b.extra("liquidation_cash_release_e6")) > 0
    assert int(b.extra("dpo_cash_release_e6")) > 0
    order = r.ev("evaluation_order").split(",")
    assert order[0] == "L6_CAJA_SEMANAL" and order.index("L2_TIEMPO_COBERTURA") < order.index(
        "L4_ABSORCION_ENTROPIA") < order.index("L7_INCENTIVOS_AUTORIDAD")


def test_shock5_excess_dead_blocked_set_matches_independent_classification(results):
    import csv

    expected = set()
    with (WT / "data" / "sample_stock_snapshot.csv").open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            eo = classify_sku(SkuStock(row["product_id"], float(row["on_hand"]), float(row["daily_demand"]),
                                       float(row["unit_cost"]), float(row["days_since_last_sale"])))
            if eo.classification in (EXCESS, DEAD):
                expected.add(row["product_id"])
    assert set(results["SHOCK-5"].ev("trunk_l4_excess_or_dead").split(",")) == expected


# ------------------------------------------------------------------------- SHOCK-6


def test_shock6_two_csvs_zero_exceptions_zero_fabricated(results):
    r = results["SHOCK-6"]
    assert r.ev("source_files") == "ventas.csv,stock.csv"
    assert r.ev("exceptions") == "0", r.ev("exception_detail")
    assert r.ev("fabricated_values") == "0"
    for law in UNEVALUABLE_AT_LEVEL0:
        w = r.law(law)
        assert w.status == "NOT_EVALUABLE", law
        assert w.metric_value is None and w.missing_columns and w.risk_if_skipped.strip(), law
    for kind in ("negotiation", "replenishment", "promo_markdown", "lead_time_shock", "cash_cut",
                 "freight_consolidation"):
        row = r.ev(f"kind_{kind}")
        for law in UNEVALUABLE_AT_LEVEL0:
            assert f"{law}=NOT_EVALUABLE" in row, (kind, law)
    for mask in ("has_book_bias", "has_cycle_count", "has_on_order", "has_unit_volume", "n_cash_weeks",
                 "n_docks", "n_locations", "n_supplier_rows"):
        assert r.ev(f"mask_{mask}") == "0", mask


def test_shock6_absent_cells_are_nan_or_none_never_zero():
    state = cs.level0_two_csv_state()
    checked = 0
    for view in (state.skus, state.suppliers, state.space, state.dock, state.cash):
        for name in vars(view):
            if not name.startswith("has_"):
                continue
            mask = getattr(view, name)
            if not isinstance(mask, np.ndarray):
                continue
            for data_name, data in vars(view).items():
                if data_name.startswith("has_") or not isinstance(data, np.ndarray) or len(data) != len(mask):
                    continue
                if mask.dtype != bool or data.dtype == bool:
                    continue
                if _pair_of(view, data_name) != name:
                    continue
                for i in np.flatnonzero(~mask):
                    v = data[i]
                    assert v is None or (isinstance(v, float) and np.isnan(v)), (type(view).__name__, data_name, i, v)
                    checked += 1
    assert checked > 0
    assert not state.cash.has_budget_cap and state.cash.budget_cap_total_e6 is None
    assert not state.governance.hat_thresholds_present and not state.governance.incentive_scheme_present


def _pair_of(view, data_name: str) -> str | None:
    """El nombre de la mascara de una columna, leido del ``to_records``/validador de la vista."""
    explicit = {
        "unit_cost_e6": "has_unit_cost", "list_price_e6": "has_list_price", "shelf_life_days": "has_shelf_life",
        "physical_count_qty": "has_cycle_count", "book_bias_pct": "has_book_bias",
        "unexplained_shrinkage_rate": "has_shrinkage", "observed_defect_rate": "has_defect_rate",
        "ira_rate": "has_ira_rate", "agreed_price_e6": "has_agreed_price", "dpo_days": "has_dpo",
        "lead_time_measured_mean": "has_lead_time_measured", "capacity_units": "has_capacity",
        "unit_volume_m3": "has_unit_volume", "used_volume_m3": "has_used_volume",
        "available_volume_m3": "has_available_volume", "overflow_3pl_cost_m3_day_e6": "has_overflow_3pl_cost",
        "arrival_rate_lambda": "has_arrival_rate", "exception_prob_pe": "has_exception_prob",
        "service_rate_h": "has_service_rate", "bypass_pressure_b": "has_bypass_pressure",
        "queue_wait_wq": "has_queue_wait", "max_wait_limit_hours": "has_max_wait_limit",
        "demurrage_cost_per_hour_e6": "has_demurrage_cost", "committed_outflow_week_e6": "has_committed_outflow",
        "cash_cap_week_e6": "has_cash_cap_week",
    }
    if data_name in explicit:
        return explicit[data_name]
    return "has_" + data_name


# ------------------------------------------------------------------ reproducibilidad


def test_two_runs_same_process_identical_sha256(results):
    first = cs.canonical_digest(tuple(results[f"SHOCK-{i}"] for i in range(1, 7)))
    second = cs.canonical_digest(cs.run_all(cs.SEED))
    assert first == second
    assert len(first) == 64


def test_separate_process_with_other_hashseed_identical_sha256(results):
    here = cs.canonical_digest(tuple(results[f"SHOCK-{i}"] for i in range(1, 7)))
    env = dict(os.environ, PYTHONHASHSEED="12345")
    out = subprocess.run(
        [sys.executable, "-c",
         "from src.simworld.coupled_shocks import run_all, canonical_digest; print(canonical_digest(run_all()))"],
        cwd=str(WT), env=env, capture_output=True, text=True, check=True, timeout=600,
    )
    assert out.stdout.strip().splitlines()[-1] == here


def test_other_seed_changes_the_world_but_not_the_verdict_direction(results):
    r = cs.run_shock_1(seed=cs.SEED + 1)
    assert r.runner_b.total_cost_e6 < r.runner_a.total_cost_e6
    # Otra semilla es otro sorteo de demanda: el costo cambia (no hay numeros fijados a mano).
    assert r.runner_a.total_cost_e6 != results["SHOCK-1"].runner_a.total_cost_e6


# ----------------------------------------------------- B sale del tronco, no del arnes


def _blinded(real):
    """Un tronco 'ciego': mismas 7 leyes, todas PASSED. B debe colapsar a A."""

    def evaluate(state, intent):
        dossier = real(state, intent)
        verdicts = tuple(
            replace(v, status="PASSED", evidence_chip="declarado",
                    metric_value=v.metric_value if v.metric_value is not None else Decimal(1),
                    missing_columns=(), risk_if_skipped="")
            for v in dossier.verdicts
        )
        return replace(dossier, verdicts=verdicts)

    return evaluate


def test_b_collapses_to_a_when_the_trunk_is_blinded(monkeypatch):
    calls = {"n": 0}
    real = cs._evaluate

    def spy(state, intent):
        calls["n"] += 1
        return real(state, intent)

    monkeypatch.setattr(cs, "_evaluate", _blinded(spy))
    for fn in (cs.run_shock_1, cs.run_shock_2, cs.run_shock_3, cs.run_shock_4):
        r = fn(cs.SEED)
        assert r.runner_b.total_cost_e6 == r.runner_a.total_cost_e6, r.shock_id
        assert r.runner_b.components_e6 == r.runner_a.components_e6, r.shock_id
    assert calls["n"] >= 4


def test_every_shock_calls_the_trunk(monkeypatch):
    seen: list[str] = []
    real = cs._evaluate

    def spy(state, intent):
        seen.append(intent.kind)
        return real(state, intent)

    monkeypatch.setattr(cs, "_evaluate", spy)
    cs.run_all(cs.SEED)
    for kind in ("negotiation", "promo_markdown", "replenishment", "freight_consolidation", "cash_cut",
                 "lead_time_shock"):
        assert kind in seen, kind
