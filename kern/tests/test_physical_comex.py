"""Tests unitarios y propiedades Hypothesis P-PHYS-4 y P-PHYS-5 para Slice 4 (Comex y CustomsClock)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from src.import_case import DocumentSlice, merge_case
from src.physical import (
    CustomsClock,
    CustomsThresholdRule,
    FxSnapshot,
    ImportShipment,
    MoneyE6,
    PortFeeBracket,
    ShipmentLine,
    valuate_shipment,
)


def test_uninsured_theoretical_2pct_vs_missing_insurance_not_evaluable() -> None:
    line = ShipmentLine("SKU-1", Decimal("10"), 42_000_000, gross_weight_kg=Decimal("10"), volume_m3=Decimal("0.05"))
    # Póliza faltante (uninsured=False, insurance=None) -> NOT_EVALUABLE
    sh_missing = ImportShipment("SH-MISS", "COURIER", "FOB", "USD", (line,), international_freight_e6=50_000_000)
    val_miss = valuate_shipment(sh_missing)
    assert val_miss.status == "NOT_EVALUABLE"
    assert "international_insurance_e6" in val_miss.missing_columns

    # Explícitamente sin seguro (uninsured=True) -> seguro teórico 2% FOB en CIF (no en flujo de seguro)
    sh_unins = ImportShipment("SH-UNINS", "COURIER", "FOB", "USD", (line,), international_freight_e6=50_000_000, uninsured=True)
    val_unins = valuate_shipment(sh_unins)
    assert val_unins.status == "PASSED"
    assert val_unins.theoretical_insurance_applied is True
    assert val_unins.fob_total_e6 == 420_000_000
    assert val_unins.cif_insurance_total_e6 == 8_400_000  # 2% de $420
    assert val_unins.actual_insurance_total_e6 == 0
    assert val_unins.regime == "SIMPLIFIED_LOW_VALUE_LE_500"
    assert val_unins.ad_valorem_total_e6 == 0  # Ley 21.713 <= $500
    assert val_unins.customs_vat_cash_outflow_e6 > 0  # 19% IVA aplica desde $0.01


def test_ley_21713_regimes_dual_fx_and_restricted_goods() -> None:
    fx = FxSnapshot("USD", "CLP", customs_rate=Decimal("950"), spot_rate=Decimal("965"))
    # Bajo $3,000 pero con visto bueno sanitario SAG -> FORMAL_DIN_RESTRICTED
    line_sag = ShipmentLine(
        "SKU-SAG", Decimal("10"), 120_000_000, gross_weight_kg=Decimal("50"), volume_m3=Decimal("0.2"),
        requires_sanitary_clearance=True, sanitary_authority="SAG",
    )
    sh_sag = ImportShipment(
        "SH-SAG", "COURIER", "FOB", "USD", (line_sag,),
        international_freight_e6=150_000_000, international_insurance_e6=20_000_000,
        destination_local_charges=MoneyE6(96_500_000_000, "CLP"), fx=fx, clearance_week=2,
    )
    val = valuate_shipment(sh_sag, reporting_currency="CLP")
    assert val.status == "PASSED"
    assert val.regime == "FORMAL_DIN_RESTRICTED"
    assert val.broker_handoff is not None and val.broker_handoff.required is True
    assert val.proration_conservation_delta_e6 == 0


def test_customs_clock_discharge_anchor_combined_vs_split_and_hazmat() -> None:
    brackets = (
        PortFeeBracket(1, 3, 200_000_000),
        PortFeeBracket(4, None, 350_000_000),
    )
    # 1. Sin discharge_date -> NOT_EVALUABLE (jamás sustituye por ETA)
    clk_no_disch = CustomsClock("CLK-0", eta_date=date(2026, 11, 1), discharge_date=None, free_days_demurrage=3, demurrage_brackets=brackets)
    ev_no = clk_no_disch.evaluate(date(2026, 11, 10))
    assert ev_no.status == "NOT_EVALUABLE"
    assert "discharge_date" in ev_no.missing_columns

    # 2. Reefer con conflicto ImportCase (+3 días aforo) + plug-in día 1
    clk_reefer = CustomsClock(
        "CLK-RF", eta_date=date(2026, 11, 1), discharge_date=date(2026, 11, 4),
        free_days_demurrage=3, demurrage_brackets=brackets,
        is_reefer=True, reefer_plugin_free_days=1, reefer_plugin_daily_rate_e6=95_000_000,
    )
    ev_rf = clk_reefer.evaluate(date(2026, 11, 9), aforo_delay_days=3)
    # discharge=Nov 4, eff_gate_out=Nov 12 -> 8 días; 5 días demurrage = 3*200 + 2*350 = $1,300; 7 días plug-in = $665 -> $1,965
    assert ev_rf.status == "VIOLATIONS"
    assert ev_rf.demurrage_e6 == 1_300_000_000
    assert ev_rf.reefer_plugin_e6 == 665_000_000
    assert ev_rf.total_e6 == 1_965_000_000

    # 3. HazMat retiro directo -> 0 días libres incluso si free_days_demurrage=5
    clk_hm = CustomsClock("CLK-HM", eta_date=date(2026, 11, 1), discharge_date=date(2026, 11, 2), free_days_demurrage=5, demurrage_brackets=brackets, is_hazmat_direct_discharge=True)
    ev_hm = clk_hm.evaluate(date(2026, 11, 4))
    assert ev_hm.demurrage_days == 2
    assert ev_hm.demurrage_e6 == 400_000_000

    # 4. ImportCase conflict propagation in reconcile_shipment_with_case
    case = merge_case([
        DocumentSlice("commercial_invoice", {"total_qty": "100", "total_value": "5000", "incoterm": "FOB", "currency": "USD"}),
        DocumentSlice("packing_list", {"total_qty": "95", "gross_weight": "500"}),
        DocumentSlice("bill_of_lading", {"bl_no": "BL-1", "gross_weight": "500"}),
    ])
    sh = ImportShipment(
        "SH-CONF", "FCL", "FOB", "USD",
        (ShipmentLine("SKU-1", Decimal("100"), 50_000_000, Decimal("500"), Decimal("2"), hs_code="8471.30"),),
        international_freight_e6=500_000_000, international_insurance_e6=50_000_000, import_case=case,
    )
    val_conf = valuate_shipment(sh)
    assert val_conf.broker_handoff is not None and val_conf.broker_handoff.required is True
    assert len(val_conf.broker_handoff.unresolved_doc_conflicts) >= 1


@settings(max_examples=200)
@given(
    n_skus=st.integers(1, 8),
    fob_base_usd=st.integers(500, 10_000),
    freight_usd=st.integers(100, 5_000),
    ins_usd=st.integers(20, 500),
    pre_usd=st.integers(50, 400),
    inland_dest_usd=st.integers(100, 1000),
    vat_pct=st.integers(0, 25),
)
def test_p_phys_4_incoterm_cif_invariance_hamilton_and_vat_isolation(
    n_skus, fob_base_usd, freight_usd, ins_usd, pre_usd, inland_dest_usd, vat_pct
) -> None:
    """P-PHYS-4: invariancia CIF ante Incoterm (EXW/FOB/CIF/DAP), conservación |Δ|=0 y aislamiento de IVA."""
    fob_total_e6 = fob_base_usd * 1_000_000
    f_e6 = freight_usd * 1_000_000
    i_e6 = ins_usd * 1_000_000
    p_e6 = pre_usd * 1_000_000
    d_e6 = inland_dest_usd * 1_000_000

    # Construir líneas cuyo FOB total suma exactamente fob_total_e6 (qty=1 por SKU)
    base_unit = fob_total_e6 // n_skus
    rem = fob_total_e6 - base_unit * n_skus
    fob_lines = [base_unit + (1 if idx < rem else 0) for idx in range(n_skus)]

    def _make_shipment(term: str, vat_rate: Decimal) -> ImportShipment:
        if term == "EXW":
            adj_total = fob_total_e6 - p_e6
        elif term == "FOB":
            adj_total = fob_total_e6
        elif term == "CIF":
            adj_total = fob_total_e6 + f_e6 + i_e6
        else:  # DAP
            adj_total = fob_total_e6 + f_e6 + i_e6 + d_e6

        # Escalar factura preservando suma exacta en shipment_currency
        u_base = adj_total // n_skus
        u_rem = adj_total - u_base * n_skus
        lines = tuple(
            ShipmentLine(
                sku_id=f"SKU-{idx}",
                qty=Decimal("1"),
                invoice_unit_price_e6=(fob_lines[idx] if term == "FOB" else (u_base + (1 if idx < u_rem else 0))),
                gross_weight_kg=Decimal(100 + idx * 25),
                volume_m3=Decimal("0.5") + Decimal(idx) * Decimal("0.2"),
                hs_code="8471.30",
            )
            for idx in range(n_skus)
        )
        return ImportShipment(
            shipment_id=f"SH-{term}",
            mode="FCL",
            incoterm=term,
            currency="USD",
            lines=lines,
            international_freight_e6=f_e6,
            international_insurance_e6=i_e6,
            origin_precarriage_e6=p_e6,
            post_import_inland_deduction_e6=d_e6,
            threshold_rule=CustomsThresholdRule(
                default_ad_valorem_rate=Decimal("0.06"),
                customs_vat_rate=vat_rate,
            ),
        )

    v_fob = valuate_shipment(_make_shipment("FOB", Decimal("0.19")))
    v_exw = valuate_shipment(_make_shipment("EXW", Decimal("0.19")))
    v_cif = valuate_shipment(_make_shipment("CIF", Decimal("0.19")))
    v_dap = valuate_shipment(_make_shipment("DAP", Decimal("0.19")))

    assert v_fob.proration_conservation_delta_e6 == 0
    assert v_exw.cif_total_e6 == v_fob.cif_total_e6 == v_cif.cif_total_e6 == v_dap.cif_total_e6
    assert v_exw.ad_valorem_total_e6 == v_fob.ad_valorem_total_e6 == v_cif.ad_valorem_total_e6 == v_dap.ad_valorem_total_e6
    assert v_exw.customs_vat_cash_outflow_e6 == v_fob.customs_vat_cash_outflow_e6 == v_cif.customs_vat_cash_outflow_e6 == v_dap.customs_vat_cash_outflow_e6

    # Aislamiento de IVA: cambiar customs_vat_rate deja inventory_landed_cost_e6 idéntico
    v_alt_vat = valuate_shipment(_make_shipment("FOB", Decimal(vat_pct) / Decimal("100")))
    assert v_alt_vat.inventory_landed_cost_e6 == v_fob.inventory_landed_cost_e6


@settings(max_examples=200)
@given(
    d1=st.integers(0, 20),
    d_delta=st.integers(0, 15),
    eq_n=st.integers(1, 4),
)
def test_p_phys_5_customs_clock_monotonicity_and_bracket_jump(d1, d_delta, eq_n) -> None:
    """P-PHYS-5: monotonicidad, 0 antes de LFD y salto marginal exacto por tramo."""
    disch = date(2026, 11, 1)
    from datetime import timedelta
    brackets = (PortFeeBracket(1, 3, 120_000_000), PortFeeBracket(4, None, 220_000_000))
    clk = CustomsClock("CLK-P", eta_date=date(2026, 10, 28), discharge_date=disch, free_days_demurrage=4, demurrage_brackets=brackets)
    ev1 = clk.evaluate(disch + timedelta(days=d1), equipment_count=eq_n)
    ev2 = clk.evaluate(disch + timedelta(days=d1 + d_delta), equipment_count=eq_n)
    assert ev1.total_e6 is not None and ev2.total_e6 is not None
    assert ev2.total_e6 >= ev1.total_e6
    if d1 <= 4:
        assert ev1.demurrage_e6 == 0
    # Salto marginal exacto de día 7 -> 8 (día 3 del tramo 1 vs día 4 del tramo 2)
    ev_t1 = clk.evaluate(disch + timedelta(days=7), equipment_count=eq_n)
    ev_t2 = clk.evaluate(disch + timedelta(days=8), equipment_count=eq_n)
    assert (ev_t2.demurrage_e6 or 0) - (ev_t1.demurrage_e6 or 0) == 220_000_000 * eq_n
