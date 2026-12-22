"""Permanent Phase P0 regression & property-based hardening tests for Kern ([1C], [3A-1])."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from nosilo_core import edge_policy, writeback
from nosilo_core.guided import EXECUTED, HANDOFF
from scm_agent.autonomy import TIER_T1, AutonomyLedger, enforce_writeback_tier
from src import decision_support
from src.decision_paths import InventoryTruthState, compra_paths, liquidar_paths
from src.diag_institucional.monto_en_juego import MEDIDO, SIN_MEDIR, Dato

T0 = 1_763_474_400.0  # fixed deterministic epoch


def _ss_policy(*, max_pct=0.15, max_abs=None, min_value=None, max_value=None, window_seconds=86400.0):
    charter = edge_policy.Charter(
        "CH-P0",
        "cfo@empresa.cl",
        1,
        max_loss=10_000.0,
        fields=frozenset({"safety_stock", "generic_metric"}),
        min_review_seconds=0.0,
    )
    return edge_policy.EdgePolicy(
        charter=charter,
        envelopes={
            "safety_stock": edge_policy.Envelope(
                field="safety_stock",
                owner="planner@empresa.cl",
                version=1,
                min_review_seconds=0.0,
                max_abs_change=max_abs,
                max_pct_change=max_pct,
                max_loss=1_000.0,
                min_value=min_value,
                max_value=max_value,
                window_seconds=window_seconds,
            ),
            "generic_metric": edge_policy.Envelope(
                field="generic_metric",
                owner="planner@empresa.cl",
                version=1,
                min_review_seconds=0.0,
                max_abs_change=max_abs,
                max_pct_change=max_pct,
                max_loss=1_000.0,
                min_value=min_value,
                max_value=max_value,
                window_seconds=window_seconds,
            ),
        },
    )


# ---------------------------------------------------------------------------
# [1C] Cumulative cross-changeset drift & bounds
# ---------------------------------------------------------------------------


def test_1c_chained_sub_threshold_edits_blocked_by_rolling_window() -> None:
    store = writeback.InMemoryStore({"SKU-1": {"safety_stock": 100.0}})
    ledger = AutonomyLedger(":memory:")
    policy = _ss_policy(max_pct=0.15, window_seconds=86400.0)
    try:
        # Step 1: +14.9% -> 114.9 -> passes T1
        cs1 = writeback.stage(
            store, "erp", {"SKU-1": {"safety_stock": 114.9}}, risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="ch-1"
        )
        out1 = enforce_writeback_tier(store, cs1, TIER_T1, now=T0, ledger=ledger, policy=policy, exposure=100.0)
        assert out1.status == EXECUTED
        assert store.read("SKU-1")["safety_stock"] == pytest.approx(114.9)

        # Step 2: another +14.9% -> 132.02 (+32.02% vs window baseline 100.0) -> MUST block to HANDOFF
        cs2 = writeback.stage(
            store,
            "erp",
            {"SKU-1": {"safety_stock": 132.02}},
            risk_tier=writeback.TIER_REVERSIBLE,
            idempotency_key="ch-2",
        )
        out2 = enforce_writeback_tier(
            store, cs2, TIER_T1, now=T0 + 60.0, ledger=ledger, policy=policy, exposure=100.0
        )
        assert out2.status == HANDOFF
        assert store.read("SKU-1")["safety_stock"] == pytest.approx(114.9)

        # Step 3 after window expires (>86400s): new +14% from 114.9 is allowed again
        cs3 = writeback.stage(
            store,
            "erp",
            {"SKU-1": {"safety_stock": round(114.9 * 1.14, 4)}},
            risk_tier=writeback.TIER_REVERSIBLE,
            idempotency_key="ch-3",
        )
        out3 = enforce_writeback_tier(
            store, cs3, TIER_T1, now=T0 + 86401.0, ledger=ledger, policy=policy, exposure=100.0
        )
        assert out3.status == EXECUTED
    finally:
        ledger.close()


def test_1c_negative_safety_stock_blocked_by_min_value_and_domain_layer() -> None:
    store = writeback.InMemoryStore({"SKU-1": {"safety_stock": 10.0}})
    policy_l0 = _ss_policy(max_pct=None, max_abs=100.0, min_value=0.0, window_seconds=None)
    cs_neg = writeback.stage(
        store, "erp", {"SKU-1": {"safety_stock": -50.0}}, risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="neg-l0"
    )
    verdict = edge_policy.evaluate(cs_neg, policy_l0, exposure=10.0)
    assert verdict.straight_through is False
    assert any("minimo" in b or "min_value" in b for b in verdict.breaches)

    # Even if Envelope omitted min_value=0.0, Layer 1 scm_agent.autonomy blocks negative safety_stock!
    ledger = AutonomyLedger(":memory:")
    try:
        policy_unbounded = _ss_policy(max_pct=None, max_abs=100.0, min_value=None, window_seconds=None)
        out = enforce_writeback_tier(
            store, cs_neg, TIER_T1, now=T0, ledger=ledger, policy=policy_unbounded, exposure=10.0
        )
        assert out.status == HANDOFF
        assert store.read("SKU-1")["safety_stock"] == 10.0
    finally:
        ledger.close()


def test_1c_oscillation_evasion_blocked() -> None:
    store = writeback.InMemoryStore({"SKU-1": {"generic_metric": 100.0}})
    ledger = AutonomyLedger(":memory:")
    policy = _ss_policy(max_pct=0.15, window_seconds=86400.0)
    try:
        # +14 -> 114
        cs1 = writeback.stage(
            store, "erp", {"SKU-1": {"generic_metric": 114.0}}, risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="osc-1"
        )
        assert enforce_writeback_tier(store, cs1, TIER_T1, now=T0, ledger=ledger, policy=policy, exposure=10.0).status == EXECUTED

        # Oscillate back -10 -> 104 (cumulative variation = |14| + |-10| = 24% > 15%, even though net 104 is only +4%)
        cs2 = writeback.stage(
            store, "erp", {"SKU-1": {"generic_metric": 104.0}}, risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="osc-2"
        )
        out2 = enforce_writeback_tier(store, cs2, TIER_T1, now=T0 + 30.0, ledger=ledger, policy=policy, exposure=10.0)
        assert out2.status == HANDOFF
        assert store.read("SKU-1")["generic_metric"] == 114.0
    finally:
        ledger.close()


def test_1c_rollback_excludes_rolled_back_edit_from_window() -> None:
    store = writeback.InMemoryStore({"SKU-1": {"safety_stock": 100.0}})
    ledger = AutonomyLedger(":memory:")
    policy = _ss_policy(max_pct=0.15, window_seconds=86400.0)
    try:
        cs1 = writeback.stage(
            store, "erp", {"SKU-1": {"safety_stock": 114.0}}, risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="rb-1"
        )
        assert enforce_writeback_tier(store, cs1, TIER_T1, now=T0, ledger=ledger, policy=policy, exposure=10.0).status == EXECUTED
        store.rollback("rb-1")
        ledger.mark_writeback_rolled_back("rb-1", rolled_back_at=T0 + 10.0)

        # Back at 100.0; new +14% -> 114.0 must pass because rb-1 was rolled back cleanly.
        cs2 = writeback.stage(
            store, "erp", {"SKU-1": {"safety_stock": 114.0}}, risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="rb-2"
        )
        out2 = enforce_writeback_tier(store, cs2, TIER_T1, now=T0 + 20.0, ledger=ledger, policy=policy, exposure=10.0)
        assert out2.status == EXECUTED
        assert store.read("SKU-1")["safety_stock"] == 114.0
    finally:
        ledger.close()


def test_1c_rolling_window_survives_sqlite_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "autonomy.sqlite3"
    policy = _ss_policy(max_pct=0.15, window_seconds=86400.0)
    store1 = writeback.InMemoryStore({"SKU-1": {"safety_stock": 100.0}})
    ledger1 = AutonomyLedger(db_path)
    try:
        cs1 = writeback.stage(
            store1, "erp", {"SKU-1": {"safety_stock": 114.0}}, risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="rst-1"
        )
        assert enforce_writeback_tier(store1, cs1, TIER_T1, now=T0, ledger=ledger1, policy=policy, exposure=10.0).status == EXECUTED
    finally:
        ledger1.close()

    # Fresh store (hydrated with ERP state 114.0) + fresh AutonomyLedger pointing at same SQLite file
    store2 = writeback.InMemoryStore({"SKU-1": {"safety_stock": 114.0}})
    ledger2 = AutonomyLedger(db_path)
    try:
        cs2 = writeback.stage(
            store2, "erp", {"SKU-1": {"safety_stock": 129.9}}, risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="rst-2"
        )
        out2 = enforce_writeback_tier(store2, cs2, TIER_T1, now=T0 + 300.0, ledger=ledger2, policy=policy, exposure=10.0)
        assert out2.status == HANDOFF
        assert store2.read("SKU-1")["safety_stock"] == 114.0
    finally:
        ledger2.close()


def test_1c_bounds_validation_json_and_tightens_monotonicity(tmp_path: Path) -> None:
    base = edge_policy.Envelope(
        field="generic_metric",
        owner="planner@empresa.cl",
        version=1,
        min_review_seconds=10.0,
        max_abs_change=20.0,
        max_pct_change=0.15,
        max_loss=1_000.0,
        min_value=0.0,
        max_value=500.0,
        window_seconds=3600.0,
    )
    # Invalid bounds rejected
    assert any("min_value" in e for e in edge_policy.validate_policy(_ss_policy(min_value=float("nan"), max_value=10.0)))
    assert any("min_value" in e for e in edge_policy.validate_policy(_ss_policy(min_value=True, max_value=10.0)))
    assert any("min_value" in e or "max_value" in e for e in edge_policy.validate_policy(_ss_policy(min_value=50.0, max_value=10.0)))
    assert any("window_seconds" in e for e in edge_policy.validate_policy(_ss_policy(window_seconds=0.0)))
    assert any("window_seconds" in e for e in edge_policy.validate_policy(_ss_policy(window_seconds=-5.0)))

    # Tightening vs loosening semantics
    stricter = edge_policy.Envelope(
        field="generic_metric",
        owner="planner@empresa.cl",
        version=2,
        min_review_seconds=10.0,
        max_abs_change=20.0,
        max_pct_change=0.15,
        max_loss=1_000.0,
        min_value=5.0,
        max_value=400.0,
        window_seconds=7200.0,
    )
    assert edge_policy.tightens(base, stricter) is True
    assert edge_policy.tightens(base, edge_policy.Envelope(**{**base.__dict__, "min_value": -1.0})) is False
    assert edge_policy.tightens(base, edge_policy.Envelope(**{**base.__dict__, "min_value": None})) is False
    assert edge_policy.tightens(base, edge_policy.Envelope(**{**base.__dict__, "max_value": 600.0})) is False
    assert edge_policy.tightens(base, edge_policy.Envelope(**{**base.__dict__, "max_value": None})) is False
    assert edge_policy.tightens(base, edge_policy.Envelope(**{**base.__dict__, "window_seconds": 1800.0})) is False
    assert edge_policy.tightens(base, edge_policy.Envelope(**{**base.__dict__, "window_seconds": None})) is False

    # JSON roundtrip via EdgePolicyStore
    path = tmp_path / "policy.json"
    doc = {
        "charter": {
            "charter_id": "CH-JSON",
            "signed_by": "cfo@empresa.cl",
            "version": 1,
            "max_loss": 5000.0,
            "min_review_seconds": 10.0,
            "fields": ["generic_metric"],
        },
        "envelopes": {
            "generic_metric": {
                "owner": "planner@empresa.cl",
                "version": 1,
                "min_review_seconds": 10.0,
                "max_abs_change": 20.0,
                "max_pct_change": 0.15,
                "max_loss": 1000.0,
                "min_value": 0.0,
                "max_value": 500.0,
                "window_seconds": 3600.0,
            }
        },
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    pstore = edge_policy.EdgePolicyStore(path)
    loaded = pstore.policy()
    assert loaded.envelopes["generic_metric"].min_value == 0.0
    assert loaded.envelopes["generic_metric"].max_value == 500.0
    assert loaded.envelopes["generic_metric"].window_seconds == 3600.0


@settings(max_examples=40, deadline=None, suppress_health_check=list(HealthCheck))
@given(
    steps=st.lists(
        st.one_of(
            st.tuples(st.just("edit"), st.floats(min_value=-25.0, max_value=25.0, allow_nan=False, allow_infinity=False)),
            st.tuples(st.just("bad"), st.sampled_from([float("nan"), float("inf"), float("-inf"), True, False])),
            st.tuples(st.just("rollback"), st.just(0.0)),
            st.tuples(st.just("restart"), st.just(0.0)),
        ),
        min_size=2,
        max_size=8,
    )
)
def test_1c_hypothesis_k_changesets_never_exceed_window_cap(tmp_path_factory, steps) -> None:
    tmp_dir = tmp_path_factory.mktemp("hyp1c")
    db_path = tmp_dir / "ledger.sqlite3"
    policy = _ss_policy(max_pct=0.15, max_abs=20.0, min_value=0.0, max_value=140.0, window_seconds=86400.0)
    store = writeback.InMemoryStore({"SKU-1": {"generic_metric": 100.0}})
    ledger = AutonomyLedger(db_path)
    now = T0
    applied_keys: list[str] = []
    try:
        for idx, (kind, delta) in enumerate(steps):
            now += 10.0
            if kind == "restart":
                cur_val = store.read("SKU-1")["generic_metric"]
                ledger.close()
                ledger = AutonomyLedger(db_path)
                store = writeback.InMemoryStore({"SKU-1": {"generic_metric": cur_val}})
                continue
            if kind == "rollback":
                if applied_keys:
                    last_key = applied_keys.pop()
                    if last_key in store.applied_keys():
                        store.rollback(last_key)
                    ledger.mark_writeback_rolled_back(last_key, rolled_back_at=now)
                continue
            cur = store.read("SKU-1")["generic_metric"]
            nxt = delta if kind == "bad" else round(cur + delta, 4)
            cs = writeback.Changeset(
                "erp",
                (writeback.Change("SKU-1", "generic_metric", cur, nxt),),
                writeback.TIER_REVERSIBLE,
                f"hk-{idx}",
            )
            if kind == "bad":
                v_bad = edge_policy.evaluate(
                    cs, policy, exposure=10.0, history=ledger.active_writeback_history(), now=now
                )
                assert v_bad.straight_through is False
                if isinstance(nxt, bool):
                    assert enforce_writeback_tier(store, cs, TIER_T1, now=now, ledger=ledger, policy=policy, exposure=10.0).status == HANDOFF
                else:
                    with pytest.raises(ValueError, match="no se puede guardar"):
                        enforce_writeback_tier(store, cs, TIER_T1, now=now, ledger=ledger, policy=policy, exposure=10.0)
            else:
                out = enforce_writeback_tier(store, cs, TIER_T1, now=now, ledger=ledger, policy=policy, exposure=10.0)
                if out.status == EXECUTED:
                    applied_keys.append(cs.idempotency_key)
            final = store.read("SKU-1")["generic_metric"]
            assert isinstance(final, (int, float)) and not isinstance(final, bool) and math.isfinite(final)
            assert 0.0 <= final <= 140.0
        # Active history total variation and net drift must stay within envelope limits.
        active = ledger.active_writeback_history(since=now - 86400.0, until=now)
        if active:
            baseline = float(active[0].before)
            final = float(store.read("SKU-1")["generic_metric"])
            total_var = sum(abs(float(r.after) - float(r.before)) for r in active)
            assert abs(final - baseline) <= 20.0 + 1e-6
            assert total_var <= 20.0 + 1e-6
            assert total_var / abs(baseline) <= 0.15 + 1e-6
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# [3A-1] liquidar_paths unmeasured price above engine markdown
# ---------------------------------------------------------------------------


def test_3a1_liquidar_absurd_operator_price_cannot_win_or_recommend() -> None:
    opts = liquidar_paths(
        unidades_excedente=1000,
        costo_unitario=10.0,
        precio_liquidacion=6.0,
        piso_recuperacion=3.0,
        precio_propuesto=50.0,
        holding_rate_anual=0.20,
        meses_retencion=6.0,
    )
    tu = next(o for o in opts if o.action == "operator:liquidate:price")
    assert tu.recommended is False
    assert tu.score == 0.0
    assert opts[0].action == "liquidate:markdown"
    assert opts[0].recommended is True
    assert "No medido" in tu.tradeoffs
    assert "elasticidad" in tu.tradeoffs


@settings(max_examples=60, deadline=None)
@given(
    unidades=st.floats(min_value=1.0, max_value=100_000.0, allow_nan=False, allow_infinity=False),
    costo=st.floats(min_value=0.1, max_value=10_000.0, allow_nan=False, allow_infinity=False),
    mult_liq=st.floats(min_value=0.1, max_value=2.0, allow_nan=False, allow_infinity=False),
    mult_prop=st.floats(min_value=1.01, max_value=20.0, allow_nan=False, allow_infinity=False),
    holding=st.one_of(st.none(), st.floats(min_value=0.05, max_value=1.0, allow_nan=False, allow_infinity=False)),
    meses=st.one_of(st.none(), st.floats(min_value=1.0, max_value=24.0, allow_nan=False, allow_infinity=False)),
)
def test_3a1_hypothesis_any_price_above_engine_never_recommended(
    unidades, costo, mult_liq, mult_prop, holding, meses
) -> None:
    precio_liq = round(costo * mult_liq, 4)
    piso = round(precio_liq * 0.5, 4)
    precio_prop = round(precio_liq * mult_prop, 4)
    if precio_prop <= precio_liq:
        precio_prop = precio_liq + 0.01
    opts = liquidar_paths(
        unidades_excedente=unidades,
        costo_unitario=costo,
        precio_liquidacion=precio_liq,
        piso_recuperacion=piso,
        precio_propuesto=precio_prop,
        holding_rate_anual=holding,
        meses_retencion=meses,
    )
    tu = next(o for o in opts if o.action == "operator:liquidate:price")
    assert tu.recommended is False
    assert tu.score == 0.0
    assert opts[0].action != "operator:liquidate:price"


# ---------------------------------------------------------------------------
# [3A-2] compra_paths inventory truth (phantom stock, unmeasured chip, low IRA)
# ---------------------------------------------------------------------------


def test_3a2_phantom_stock_prevents_status_quo_risk_free_win() -> None:
    estado = InventoryTruthState(
        chip=MEDIDO,
        book_bias_pct=-25.0 / 35.0,  # ERP $35k vs $10k fisico real
        inventory_record_accuracy=0.65,
    )
    opts = compra_paths(
        monto_compra=25_000.0,
        inventario_actual_valor=35_000.0,
        cogs_anual=365_000.0,
        ventas_anual=547_500.0,
        dio_objetivo_max=30.0,
        lead_time_dias=20.0,
        estado_inventario=estado,
    )
    nada = next(o for o in opts if o.action == "status_quo:purchase:none")
    assert opts[0].action != "status_quo:purchase:none"
    assert nada.recommended is False
    assert "Margen en riesgo $5,000" in nada.tradeoffs
    assert "Stock fantasma ajustado" in nada.tradeoffs


def test_3a2_unmeasured_dato_chip_puts_status_quo_unmeasured() -> None:
    estado = InventoryTruthState.from_dato(SIN_MEDIR)
    opts = compra_paths(
        monto_compra=25_000.0,
        inventario_actual_valor=35_000.0,
        cogs_anual=365_000.0,
        ventas_anual=547_500.0,
        dio_objetivo_max=30.0,
        lead_time_dias=20.0,
        estado_inventario=estado,
    )
    nada = next(o for o in opts if o.action == "status_quo:purchase:none")
    assert opts[-1].action == "status_quo:purchase:none"
    assert nada.recommended is False
    assert nada.score == 0.0
    assert "No medido" in nada.summary
    assert "Margen en riesgo $0" not in nada.tradeoffs


def test_3a2_low_ira_blocks_zero_risk_status_quo_win() -> None:
    estado = InventoryTruthState(
        chip=MEDIDO,
        book_bias_pct=0.0,
        inventory_record_accuracy=0.70,
        ira_min_para_auto=0.85,
    )
    opts = compra_paths(
        monto_compra=25_000.0,
        inventario_actual_valor=35_000.0,
        cogs_anual=365_000.0,
        ventas_anual=547_500.0,
        dio_objetivo_max=30.0,
        lead_time_dias=20.0,
        estado_inventario=estado,
    )
    nada = next(o for o in opts if o.action == "status_quo:purchase:none")
    assert opts[0].action != "status_quo:purchase:none"
    assert nada.recommended is False
    assert nada.score == 0.0


def test_3a2_aprobar_compra_passthrough_and_backcompat() -> None:
    legacy = decision_support.aprobar_compra(
        monto_compra=50_000.0,
        inventario_actual_valor=100_000.0,
        cogs_anual=400_000.0,
        ventas_anual=600_000.0,
        dio_objetivo_max=90.0,
        lead_time_dias=30.0,
    )
    assert legacy.opciones[0].action == "status_quo:purchase:none"

    estado = InventoryTruthState.from_dato(Dato(100_000.0, MEDIDO), book_bias_pct=-0.75, inventory_record_accuracy=0.60)
    card = decision_support.aprobar_compra(
        monto_compra=25_000.0,
        inventario_actual_valor=100_000.0,
        cogs_anual=400_000.0,
        ventas_anual=600_000.0,
        dio_objetivo_max=90.0,
        lead_time_dias=30.0,
        estado_inventario=estado,
    )
    assert card.opciones[0].action != "status_quo:purchase:none"
    assert card.supuestos["estado_inventario"]["chip"] == MEDIDO
    assert card.supuestos["estado_inventario"]["book_bias_pct"] == pytest.approx(-0.75)


def test_3a2_validation_rejects_bad_inputs() -> None:
    with pytest.raises(ValueError):
        InventoryTruthState(chip="inventado")
    with pytest.raises(ValueError):
        InventoryTruthState(chip=MEDIDO, book_bias_pct=float("nan"))
    with pytest.raises(ValueError):
        InventoryTruthState(chip=MEDIDO, book_bias_pct=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        InventoryTruthState(chip=MEDIDO, inventory_record_accuracy=1.2)
    with pytest.raises(ValueError):
        InventoryTruthState(chip=MEDIDO, ira_min_para_auto=float("inf"))


@settings(max_examples=80, deadline=None)
@given(
    inventario=st.floats(min_value=1.0, max_value=500_000.0, allow_nan=False, allow_infinity=False),
    bias=st.one_of(st.none(), st.floats(min_value=-0.99, max_value=0.5, allow_nan=False, allow_infinity=False)),
    ira=st.one_of(st.none(), st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False)),
    chip=st.sampled_from(["medido", "declarado", "no_medido", "sin_medir"]),
)
def test_3a2_hypothesis_unreliable_inventory_never_wins_as_zero_risk(
    inventario, bias, ira, chip
) -> None:
    estado = InventoryTruthState(
        chip=chip,
        book_bias_pct=bias,
        inventory_record_accuracy=ira,
        ira_min_para_auto=0.85,
    )
    opts = compra_paths(
        monto_compra=25_000.0,
        inventario_actual_valor=inventario,
        cogs_anual=365_000.0,
        ventas_anual=547_500.0,
        dio_objetivo_max=30.0,
        lead_time_dias=20.0,
        estado_inventario=estado,
    )
    nada = next(o for o in opts if o.action == "status_quo:purchase:none")
    unreliable = (
        chip in {"no_medido", "sin_medir"}
        or (bias is not None and bias < 0.0)
        or (ira is not None and ira < 0.85)
    )
    if unreliable:
        assert not (nada.recommended and "Margen en riesgo $0" in nada.tradeoffs)
