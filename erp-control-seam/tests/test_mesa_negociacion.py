"""Pruebas unitarias, de propiedades Hypothesis y de aislamiento AST para ``mesa_negociacion``."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st
import pytest

from erp_control_seam.adapters.level0 import (
    SkuDemandProfile,
    estimate_approval_latency_capital,
    p2p_assertions,
)
from erp_control_seam.adapters.level0.canonical import open_canonical
from erp_control_seam.adapters.level0.contract import APPROVAL_STEPS_TEMPLATE, Level0Options, Level0Sources
from erp_control_seam.adapters.level0.netsuite import NetSuiteSavedSearchNormalizer
from mesa_negociacion import (
    CONTRATO,
    FLUJO,
    GENESIS,
    PRODUCTOR,
    AbsorptionEnvelopeInput,
    ExternalCapacityRates,
    PrivateVaultLeakError,
    build_advisory_envelope,
    build_advisory_stream,
    build_negotiation_framework,
    emit_sample_mesa_stream,
    enrich_with_costura_p2p_findings,
    evaluate_out_of_margin_advisory,
    from_costura_p2p_findings,
    from_kern_trunk_demo_report,
    prepare_mesa_advisory,
    verify_envelope_chain,
    write_envelopes_jsonl,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MESA_SRC_DIR = REPO_ROOT / "src" / "mesa_negociacion"
KERN_DEMO_JSON = (
    Path(os.environ.get("NARVI_KERN_PATH") or str(REPO_ROOT.parent / "kern"))
    / "deliverables"
    / "trunk_demo"
    / "trunk_demo.json"
)
MELLON_ENVELOPE_CLI = Path(
    os.environ.get("NARVI_MELLON_CONTRACT_PATH")
    or str(REPO_ROOT.parent / "contracts" / "event-envelope" / "envelope.py")
)


def _base_input(**overrides: object) -> AbsorptionEnvelopeInput:
    defaults: dict[str, object] = {
        "sku": "SKU-MESA-01",
        "kraljic_quadrant": "leverage",
        "qualified_alternates": 3,
        "participants_include_horizontal_competitors": False,
        "buyer_incentive_scheme": "ppv_only",
        "negotiated_qty": 100,
        "baseline_qty": 100,
        "baseline_unit_price_e6": 10_000_000,
        "negotiated_unit_price_e6": 9_000_000,
        "unit_volume_m3": Decimal("0.20"),
        "available_volume_m3": Decimal("50.00"),
        "used_volume_m3": Decimal("20.00"),
        "daily_demand_units": Decimal("10"),
        "shelf_life_days": Decimal("30"),
        "sku_eo_status": "healthy",
        "runway_days": Decimal("15"),
        "measured_lead_time_p90_days": Decimal("12"),
        "dock_pressure_b": Decimal("0.45"),
        "weekly_cash_cap_e6": 5_000_000_000,
        "committed_weekly_outflow_e6": 500_000_000,
        "unit_margin_e6": 3_000_000,
    }
    defaults.update(overrides)
    return AbsorptionEnvelopeInput(**defaults)  # type: ignore[arg-type]


def _full_rates(**overrides: object) -> ExternalCapacityRates:
    defaults: dict[str, object] = {
        "storage_3pl_m3_day_e6": 1_500_000,
        "storage_days": 20,
        "double_freight_per_m3_e6": 25_000_000,
        "handling_in_out_per_m3_e6": 12_000_000,
        "insurance_and_shrink_pct": Decimal("0.015"),
        "short_term_credit_annual_rate": Decimal("0.18"),
        "financing_bridge_days": 30,
        "overtime_shift_cost_e6": 450_000_000,
        "staggered_unit_price_e6": 9_400_000,
        "extra_admin_freight_per_wave_e6": 250_000_000,
        "planned_staggered_waves": 3,
    }
    defaults.update(overrides)
    return ExternalCapacityRates(**defaults)  # type: ignore[arg-type]


def test_verde_within_all_internal_margins() -> None:
    adv = evaluate_out_of_margin_advisory(_base_input(), _full_rates())
    assert adv.band == "VERDE_ABSORBIBLE_INTERNO"
    assert not adv.requires_external_capacity
    assert adv.external_solution_viable
    assert adv.total_known_external_costs_e6 == 0
    assert adv.conservation_delta_e6 == 0
    assert adv.cost_breakdown == ()
    assert "DENTRO DE MARGEN" in adv.emphatic_warning


def test_amarillo_viable_with_external_3pl_warehouse_and_explicit_costs() -> None:
    # Bodega libre: 30 m3 => techo espacio = 150 u. Lote negociado: 250 u => desborde 100 u (20 m3).
    # Descuento: $2.00/u * 250 u = $5,000, pero usamos unidades en $100 -> $200/u * 250? Mejor escala real:
    inp = _base_input(
        negotiated_qty=250,
        baseline_qty=250,
        baseline_unit_price_e6=200_000_000,  # USD 200.00
        negotiated_unit_price_e6=170_000_000,  # USD 170.00 (-15%, ahorro bruto USD 7,500)
        weekly_cash_cap_e6=60_000_000_000,
        committed_weekly_outflow_e6=0,
    )
    adv = evaluate_out_of_margin_advisory(inp, _full_rates())
    assert adv.band == "AMARILLO_REQUIERE_CAPACIDAD_EXTERNA_CON_COSTO"
    assert adv.requires_external_capacity
    assert adv.external_solution_viable
    assert adv.ceiling.binding_dimension == "espacio_bodega_m3"
    assert adv.ceiling.binding_ceiling_units == 150
    assert adv.ceiling.excess_units_over_ceiling == 100
    assert adv.ceiling.overflow_m3 == Decimal("20.00")

    codes = {item.code for item in adv.cost_breakdown}
    assert codes == {
        "arriendo_3pl",
        "doble_flete_traslado",
        "manipulacion_in_out_3pl",
        "seguro_y_merma_traslado",
    }
    assert adv.gross_discount_savings_e6 == 7_500_000_000
    assert 0 < adv.total_known_external_costs_e6 < adv.gross_discount_savings_e6
    assert adv.net_benefit_vs_baseline_e6 > 0
    assert adv.conservation_delta_e6 == 0
    assert adv.breakeven_discount_pct is not None
    assert "VIABLE SOLO CONTRATANDO CAPACIDAD EXTERNA" in adv.emphatic_warning


def test_rojo_perishable_moq_and_3pl_destroys_margin_recommends_staggered() -> None:
    # Descuento 10% con MOQ 3x en SKU perecible + bodega al 88% + sobregiro caja + muelle B=0.88
    inp = _base_input(
        negotiated_qty=600,
        baseline_qty=200,
        baseline_unit_price_e6=20_000_000,
        negotiated_unit_price_e6=18_000_000,  # ahorro bruto USD 1,200
        unit_volume_m3=Decimal("0.20"),
        available_volume_m3=Decimal("100.00"),
        used_volume_m3=Decimal("88.00"),  # libre = 12 m3 => max 60 u espacio
        daily_demand_units=Decimal("10"),
        shelf_life_days=Decimal("20"),  # max 200 u caducidad => 400 u merma inevitable
        dock_pressure_b=Decimal("0.88"),
        weekly_cash_cap_e6=5_000_000_000,
        committed_weekly_outflow_e6=0,
        kern_violated_laws=("L3_ESPACIO_M3", "L4_ABSORCION_ENTROPIA", "L6_CAJA_SEMANAL"),
    )
    adv = evaluate_out_of_margin_advisory(inp, _full_rates())
    assert adv.band == "ROJO_DESTRUYE_VALOR_FUERA_DE_MARGEN"
    assert adv.requires_external_capacity
    assert not adv.external_solution_viable
    assert adv.ceiling.spoilage_excess_units == 400
    assert adv.net_benefit_vs_baseline_e6 < 0
    codes = {item.code for item in adv.cost_breakdown}
    assert {"arriendo_3pl", "doble_flete_traslado", "merma_vencimiento", "costo_financiero_puente", "turno_extra_muelle"} <= codes
    assert "NO evita vencimiento" in adv.emphatic_warning
    ext_opt = next(c for c in adv.counterfactuals if c.option_id == "lote_con_capacidad_externa")
    assert not ext_opt.feasible


def test_honest_degradation_when_external_tariffs_or_internal_data_missing() -> None:
    inp = _base_input(negotiated_qty=250, weekly_cash_cap_e6=None)
    adv = evaluate_out_of_margin_advisory(inp, ExternalCapacityRates())
    assert adv.band == "AMARILLO_REQUIERE_CAPACIDAD_EXTERNA_CON_COSTO"
    assert adv.requires_external_capacity
    assert not adv.external_solution_viable
    assert "weekly_cash_cap_e6" in adv.ceiling.unmeasured_internal_dimensions
    assert "storage_3pl_m3_day_e6/storage_days" in adv.unmeasured_external_tariffs
    assert "double_freight_per_m3_e6" in adv.unmeasured_external_tariffs

    # Tampoco certifica VERDE si faltan mediciones internas aunque qty aparente ser chica
    partial_green = _base_input(negotiated_qty=10, available_volume_m3=None, used_volume_m3=None)
    adv_partial = evaluate_out_of_margin_advisory(partial_green, _full_rates())
    assert adv_partial.band != "VERDE_ABSORBIBLE_INTERNO"


def test_framework_brief_routes_all_four_regimes() -> None:
    antitrust = build_negotiation_framework(_base_input(participants_include_horizontal_competitors=True))
    assert antitrust.primary_framework == "BLOQUEO_ANTITRUST_LEGAL"
    assert antitrust.antitrust_blocked
    assert not antitrust.auction_allowed

    holdup = build_negotiation_framework(
        _base_input(
            kraljic_quadrant="strategic",
            qualified_alternates=1,
            cachon_coordinating_contracts=("buyback", "revenue_sharing"),
        )
    )
    assert holdup.primary_framework == "CONTRATO_RELACIONAL_Y_COORDINACION_CACHON"
    assert not holdup.auction_allowed
    assert holdup.auction_veto_reason and "VETO_AUCTION_ON_SPECIFIC_ASSETS" in holdup.auction_veto_reason
    assert "Holmström" in holdup.ppv_vs_tco_warning or holdup.ppv_vs_tco_warning is not None

    auction = build_negotiation_framework(_base_input(kraljic_quadrant="leverage", qualified_alternates=4))
    assert auction.primary_framework == "SUBASTA_MULTI_ATRIBUTO_TCO_CON_CONTROLES"
    assert auction.auction_allowed

    bilateral = build_negotiation_framework(
        _base_input(kraljic_quadrant="non_critical", qualified_alternates=2, buyer_incentive_scheme="tco_aligned")
    )
    assert bilateral.primary_framework == "NEGOCIACION_BILATERAL_3D_MESO_Y_DESARROLLO_ALTERNO"
    assert not bilateral.auction_allowed
    assert bilateral.ppv_vs_tco_warning is None


def test_data_fencing_and_event_envelope_chain() -> None:
    canary = "SUP-SECRETO-BATNA-999"
    with pytest.raises(PrivateVaultLeakError):
        prepare_mesa_advisory(_base_input(sku=canary), _full_rates(), forbidden_vault_markers=(canary,))

    pkg1 = prepare_mesa_advisory(_base_input(sku="SKU-1"), _full_rates(), forbidden_vault_markers=(canary,))
    pkg2 = prepare_mesa_advisory(
        _base_input(sku="SKU-2", negotiated_qty=250, baseline_unit_price_e6=200_000_000, negotiated_unit_price_e6=170_000_000),
        _full_rates(),
        forbidden_vault_markers=(canary,),
    )
    pkg1_repeat = prepare_mesa_advisory(_base_input(sku="SKU-1"), _full_rates(), forbidden_vault_markers=(canary,))
    assert pkg1.sha256_package == pkg1_repeat.sha256_package

    env1 = build_advisory_envelope(pkg1, seq=1, prev_hash=GENESIS, forbidden_vault_markers=(canary,))
    env2 = build_advisory_envelope(pkg2, seq_no=2, prev_hash=env1["hash"], forbidden_vault_markers=(canary,))
    assert env1["contract"] == CONTRATO
    assert env1["producer"] == PRODUCTOR
    assert env1["stream"] == FLUJO
    assert env1["seq"] == 1
    assert env1["kind"] == "proposal"
    assert env1["actor"] == {"type": "system", "role": "comprador", "seal": None}
    assert env1["signature_ref"] is None
    assert env1["objects"] == [{"type": "sku", "id": "SKU-1"}]
    assert 1 <= len(env1["summary"]) <= 280
    assert env1["occurred_at"] == "2026-11-25T00:00:00Z"
    assert env1["recorded_at"] == "2026-11-25T00:00:00Z"
    assert "stream_id" not in env1
    assert "seq_no" not in env1
    assert "emitted_at_utc" not in env1
    assert verify_envelope_chain([env1, env2]) == []

    tampered_seq = dict(env2)
    tampered_seq["seq"] = 99
    assert verify_envelope_chain([env1, tampered_seq]) != []

    tampered_unknown = dict(env2)
    tampered_unknown["seq_no"] = 2
    assert verify_envelope_chain([env1, tampered_unknown]) != []

    tampered_float = dict(env2)
    tampered_float["payload"] = {**env2["payload"], "bad_float": 1.25}
    assert verify_envelope_chain([env1, tampered_float]) != []

    with pytest.raises(PrivateVaultLeakError):
        build_advisory_envelope(
            pkg1,
            seq=1,
            prev_hash=GENESIS,
            extra_objects=[{"type": "nota", "id": canary}],
            forbidden_vault_markers=(canary,),
        )


def test_decoupled_kern_json_bridge_primary_and_shock() -> None:
    sample_report = {
        "primary_dossier": {
            "sku_ids": ["SKU-DEMO-01"],
            "verdicts": [
                {"law_id": "L1_MASA_FISICA", "status": "PASSED"},
                {"law_id": "L2_TIEMPO_COBERTURA", "status": "VIOLATIONS"},
                {"law_id": "L7_INCENTIVOS_AUTORIDAD", "status": "VIOLATIONS"},
            ],
        },
        "negotiation_mesa": {
            "sku": "SKU-DEMO-01",
            "demand_units": 360,
            "handoff_packet": {
                "visible_sheet": {
                    "visible_buyer_params": {
                        "kraljic_quadrant": "leverage",
                        "qualified_alternates": 2,
                        "demand_units": 360,
                        "best_landed_per_unit_e6": 10_400_000,
                        "days_to_stockout": "8.0",
                        "measured_lead_time_p90_days": "11.0",
                    }
                }
            },
            "cachon_coordination": {
                "contracts": [
                    {"contract_type": "wholesale", "coordinates_channel": False},
                    {"contract_type": "buyback", "coordinates_channel": True},
                ]
            },
        },
        "shocks": [
            {
                "shock_id": "SHOCK-4",
                "laws": [{"law_id": "L5_COLAS_BYPASS", "status": "VIOLATIONS"}],
                "evidence": [["trunk_b", "0.88"]],
            }
        ],
    }
    inp_main = from_kern_trunk_demo_report(sample_report)
    pkg_main = prepare_mesa_advisory(inp_main, _full_rates(), source_mode="kern_snapshot")
    assert pkg_main.sku == "SKU-DEMO-01"
    assert pkg_main.advisory.ceiling.runway_gap_days == Decimal("3.0")
    assert "L2_TIEMPO_COBERTURA" in inp_main.kern_violated_laws

    inp_shock = from_kern_trunk_demo_report(sample_report, shock_id="SHOCK-4")
    assert inp_shock.dock_pressure_b == Decimal("0.88")

    if KERN_DEMO_JSON.is_file():
        live_rep = json.loads(KERN_DEMO_JSON.read_text(encoding="utf-8"))
        live_inp = from_kern_trunk_demo_report(live_rep)
        live_pkg = prepare_mesa_advisory(live_inp, _full_rates(), source_mode="kern_live_snapshot")
        assert live_pkg.sku == "SKU-DEMO-01"
        assert "L2_TIEMPO_COBERTURA" in live_inp.kern_violated_laws


@given(
    qty=st.integers(min_value=10, max_value=2000),
    base_price_e6=st.integers(min_value=1_000_000, max_value=500_000_000),
    discount_pct=st.integers(min_value=0, max_value=30),
    storage_a_e6=st.integers(min_value=100_000, max_value=20_000_000),
    storage_delta_e6=st.integers(min_value=0, max_value=20_000_000),
)
@settings(max_examples=100, deadline=None)
def test_hypothesis_cost_conservation_and_monotonic_3pl(
    qty: int,
    base_price_e6: int,
    discount_pct: int,
    storage_a_e6: int,
    storage_delta_e6: int,
) -> None:
    neg_price_e6 = (base_price_e6 * (100 - discount_pct)) // 100
    inp = _base_input(
        negotiated_qty=qty,
        baseline_qty=qty,
        baseline_unit_price_e6=base_price_e6,
        negotiated_unit_price_e6=neg_price_e6,
    )
    adv_a = evaluate_out_of_margin_advisory(inp, _full_rates(storage_3pl_m3_day_e6=storage_a_e6))
    adv_b = evaluate_out_of_margin_advisory(inp, _full_rates(storage_3pl_m3_day_e6=storage_a_e6 + storage_delta_e6))
    assert adv_a.conservation_delta_e6 == 0
    assert adv_b.conservation_delta_e6 == 0
    assert sum(item.amount_e6 for item in adv_b.cost_breakdown) == adv_b.total_known_external_costs_e6
    assert adv_b.total_known_external_costs_e6 >= adv_a.total_known_external_costs_e6


def test_ast_isolation_from_kern_and_mellon() -> None:
    forbidden_roots = {"kern", "nosilo_core", "scm_agent", "mellon", "fdekit"}
    for py_path in sorted(MESA_SRC_DIR.glob("*.py")):
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_roots, f"{py_path.name} importa {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in forbidden_roots, f"{py_path.name} importa {node.module}"


def _assert_strict_event_envelope_v1(raw_lines: list[str]) -> None:
    required = {
        "contract",
        "producer",
        "stream",
        "seq",
        "event_id",
        "event_type",
        "kind",
        "actor",
        "objects",
        "summary",
        "occurred_at",
        "recorded_at",
        "payload_sha256",
        "signature_ref",
        "prev_hash",
        "hash",
    }
    optional = {"payload", "attachments"}
    assert raw_lines
    prev = GENESIS
    for idx, line in enumerate(raw_lines, start=1):
        def _fail_float(txt: str) -> float:
            raise AssertionError(f"float detectado en JSONL: {txt}")

        obj = json.loads(line, parse_float=_fail_float)
        assert required <= set(obj)
        assert set(obj) <= (required | optional)
        assert obj["contract"] == "event-envelope/1"
        assert obj["producer"] == "mesa-de-negociacion"
        assert obj["stream"] == "negociacion"
        assert obj["seq"] == idx
        assert obj["kind"] == "proposal"
        assert obj["actor"] == {"type": "system", "role": "comprador", "seal": None}
        assert obj["signature_ref"] is None
        assert 1 <= len(obj["summary"]) <= 280
        assert obj["prev_hash"] == prev
        assert len(obj["payload_sha256"]) == 64
        assert len(obj["hash"]) == 64
        prev = obj["hash"]


def test_mesa_stream_validates_against_canonical_contract_and_mellon_cli(tmp_path: Path) -> None:
    sample_jsonl = tmp_path / "mesa.jsonl"
    envelopes = emit_sample_mesa_stream(sample_jsonl, occurred_at="2026-11-29T08:00:00Z")
    assert len(envelopes) == 2
    assert verify_envelope_chain(envelopes) == []

    lines = sample_jsonl.read_text(encoding="utf-8").splitlines()
    _assert_strict_event_envelope_v1(lines)

    cli_jsonl = tmp_path / "mesa_cli.jsonl"
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    proc_emit = subprocess.run(
        [sys.executable, "-m", "mesa_negociacion.eventos", "--salida", str(cli_jsonl)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_emit.returncode == 0, proc_emit.stderr
    assert "OK: 2 sobres de mesa-de-negociacion/negociacion" in proc_emit.stdout

    direct_jsonl = tmp_path / "mesa_direct.jsonl"
    proc_direct = subprocess.run(
        [sys.executable, str(MESA_SRC_DIR / "eventos.py"), "--salida", str(direct_jsonl)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_direct.returncode == 0, proc_direct.stderr
    _assert_strict_event_envelope_v1(direct_jsonl.read_text(encoding="utf-8").splitlines())

    if MELLON_ENVELOPE_CLI.is_file():
        proc_verify = subprocess.run(
            [sys.executable, str(MELLON_ENVELOPE_CLI), "verify", str(sample_jsonl), str(cli_jsonl), str(direct_jsonl)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_verify.returncode == 0, proc_verify.stdout + proc_verify.stderr
        assert proc_verify.stdout.count("chain intact") == 3


def test_costura_level0_p2p_bridge_split_orders_agreed_prices_and_latency(tmp_path: Path) -> None:
    po_header = "Internal ID,Document Number,Date,Name: Internal ID,Item: Internal ID,Quantity,Item Rate,Amount,Currency"
    agreed_header = "Document Number,Name: Internal ID,Item: Internal ID,Item Rate,Currency,Start Date,End Date"
    steps_header = ",".join(APPROVAL_STEPS_TEMPLATE.values())

    po_path = tmp_path / "po_lines.csv"
    po_path.write_text(
        "\n".join(
            [
                po_header,
                # Split orders to V1 within threshold (threshold=1000 minor units => $10.00; each $8.00, combined $16.00)
                "101,PO-101,11/05/2026,V1,SKU-MESA-01,1,8.00,8.00,USD",
                "102,PO-102,11/05/2026,V1,SKU-MESA-01,1,8.00,8.00,USD",
                # Price over agreement (agreed=10.00, ordered=12.00 > 2% tol) + off-contract purchase (V2 has no agreement)
                "103,PO-103,11/06/2026,V1,SKU-MESA-01,1,12.00,12.00,USD",
                "104,PO-104,11/06/2026,V2,SKU-MESA-01,1,11.00,11.00,USD",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    agreed_path = tmp_path / "agreed_prices.csv"
    agreed_path.write_text(
        "\n".join(
            [
                agreed_header,
                "AG-100,V1,SKU-MESA-01,10.00,USD,01/01/2026,12/31/2026",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    steps_path = tmp_path / "approval_steps.csv"
    steps_path.write_text(
        "\n".join(
            [
                steps_header,
                "S-201,PO-103,SKU-MESA-01,APPROVAL_QUEUE,2026-11-06T08:00:00Z,2026-11-08T08:00:00Z,U1,24X7",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    conn = open_canonical(":memory:")
    try:
        NetSuiteSavedSearchNormalizer(Level0Options(date_format="MDY")).normalize(
            Level0Sources(po_lines=po_path, agreed_prices=agreed_path, approval_steps=steps_path),
            conn,
        )
        results = p2p_assertions.run_p2p_assertions(
            conn,
            in_scope_from="2026-11-01",
            split_threshold_minor={"USD": 1_000},
            split_window_days=1,
            split_ceiling=Decimal("2.0"),
            agreed_price_tolerance_pct=Decimal("0.02"),
            max_approval_latency_hours=Decimal("24"),
        )
        latency_report = estimate_approval_latency_capital(
            conn,
            in_scope_from="2026-11-01",
            sku_profiles=[
                SkuDemandProfile(
                    sku="SKU-MESA-01",
                    currency="USD",
                    unit_cost_minor=1_000,
                    mean_daily_demand=Decimal("10"),
                    daily_demand_std=Decimal("3"),
                    base_lead_time_days=Decimal("5"),
                )
            ],
            cycle_service_level=Decimal("0.95"),
        )
    finally:
        conn.close()

    assert results["P2P_4_SPLIT_ORDERS"].status == "VIOLATIONS"
    assert results["P2P_7_PRICE_OVER_AGREEMENT"].status == "VIOLATIONS"
    assert results["P2P_8_OFF_CONTRACT_PURCHASE"].status == "VIOLATIONS"
    assert results["P2P_9_APPROVAL_LATENCY"].status == "VIOLATIONS"

    base_inp = _base_input(sku="SKU-MESA-01")
    enriched_inp = from_costura_p2p_findings(results, base_input=base_inp, latency_report=latency_report)
    assert len(enriched_inp.costura_p2p_findings) == 4

    pkg = enrich_with_costura_p2p_findings(
        base_inp,
        results,
        rates=_full_rates(),
        latency_report=latency_report,
    )
    assert pkg.source_mode == "costura_p2p_bridge"
    assert pkg.advisory.conservation_delta_e6 == 0
    assert len(pkg.framework.costura_p2p_alerts) == 4
    assert pkg.advisory.costura_p2p_alerts == pkg.framework.costura_p2p_alerts
    alerts_joined = "\n".join(pkg.advisory.costura_p2p_alerts)
    assert "P2P_4_SPLIT_ORDERS" in alerts_joined
    assert "P2P_7_PRICE_OVER_AGREEMENT" in alerts_joined
    assert "P2P_8_OFF_CONTRACT_PURCHASE" in alerts_joined
    assert "P2P_9_APPROVAL_LATENCY" in alerts_joined
    assert "demora media 2.0000d" in alerts_joined
    assert "ALERTAS COSTURA P2P" in pkg.advisory.emphatic_warning
    assert "Resolver alertas P2P de Costura" in pkg.advisory.recommended_action
    assert any(p.pillar_id == "COSTURA_P2P_NIVEL_0" for p in pkg.framework.pillars)
    assert any("P2P_4" in lv for lv in pkg.framework.meso_trade_levers)
    assert any("P2P_7/P2P_8" in lv for lv in pkg.framework.meso_trade_levers)
    assert any("P2P_9" in lv for lv in pkg.framework.meso_trade_levers)

    # También debe enriquecer limpiamente un MesaAdvisoryPackage ya construido sin duplicar pilares.
    pkg_direct = prepare_mesa_advisory(base_inp, _full_rates())
    pkg_re_enriched = enrich_with_costura_p2p_findings(pkg_direct, results, latency_report=latency_report)
    assert pkg_re_enriched.advisory.costura_p2p_alerts == pkg.advisory.costura_p2p_alerts
    assert sum(1 for p in pkg_re_enriched.framework.pillars if p.pillar_id == "COSTURA_P2P_NIVEL_0") == 1

    # El sobre emitido para el paquete enriquecido valida contra el contrato y Mellon CLI.
    stream = build_advisory_stream([pkg], occurred_at="2026-11-29T08:30:00Z")
    assert verify_envelope_chain(stream) == []
    out_jsonl = tmp_path / "bridged.jsonl"
    write_envelopes_jsonl(out_jsonl, stream)
    _assert_strict_event_envelope_v1(out_jsonl.read_text(encoding="utf-8").splitlines())
    if MELLON_ENVELOPE_CLI.is_file():
        proc = subprocess.run(
            [sys.executable, str(MELLON_ENVELOPE_CLI), "verify", str(out_jsonl)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr

    # Clean / NOT_EVALUABLE no disparan alertas falsas y Data Fencing bloquea fugas desde Costura.
    clean_pkg = enrich_with_costura_p2p_findings(
        base_inp,
        {
            "P2P_4_SPLIT_ORDERS": {"status": "CLEAN", "rows": []},
            "P2P_7_PRICE_OVER_AGREEMENT": {"status": "NOT_EVALUABLE", "reason": "NO_AGREED_PRICES"},
        },
        rates=_full_rates(),
    )
    assert clean_pkg.advisory.costura_p2p_alerts == ()
    assert clean_pkg.framework.costura_p2p_alerts == ()

    canary = "BOVEDA-CANARY-LEAK-777"
    with pytest.raises(PrivateVaultLeakError):
        enrich_with_costura_p2p_findings(
            base_inp,
            {"P2P_4_SPLIT_ORDERS": {"status": "VIOLATIONS", "rows": [("po:1", "SPLIT_ORDER", f"ref {canary}")]}},
            forbidden_vault_markers=(canary,),
        )

