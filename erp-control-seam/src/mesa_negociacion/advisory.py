"""Evaluación de techo interno de absorción y aviso enfático de costos fuera de margen."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP

from .contracts import (
    EXACT_CTX,
    AbsorptionEnvelopeInput,
    AdvisoryBand,
    CounterfactualOption,
    ExternalCapacityRates,
    ExternalCostLineItem,
    InternalAbsorptionCeiling,
    OutOfMarginAdvisory,
    decimal_to_e6,
    e6_to_decimal,
    fmt_usd_e6,
    format_costura_p2p_alerts,
)

_ZERO = Decimal("0")
_DOCK_CRITICAL = Decimal("0.80")
_DAYS_YEAR = Decimal("365")


def _space_ceiling(inp: AbsorptionEnvelopeInput) -> tuple[int | None, Decimal | None, list[str]]:
    if (
        inp.available_volume_m3 is None
        or inp.used_volume_m3 is None
        or inp.unit_volume_m3 is None
        or inp.unit_volume_m3 <= _ZERO
    ):
        missing = [
            name
            for name, val in (
                ("available_volume_m3", inp.available_volume_m3),
                ("used_volume_m3", inp.used_volume_m3),
                ("unit_volume_m3", inp.unit_volume_m3),
            )
            if val is None or (name == "unit_volume_m3" and val <= _ZERO)
        ]
        return None, None, missing
    free_m3 = max(_ZERO, EXACT_CTX.subtract(inp.available_volume_m3, inp.used_volume_m3))
    max_units = int(EXACT_CTX.divide(free_m3, inp.unit_volume_m3).to_integral_value(rounding=ROUND_FLOOR))
    projected_m3 = EXACT_CTX.multiply(inp.unit_volume_m3, Decimal(inp.negotiated_qty))
    overflow_m3 = max(_ZERO, EXACT_CTX.subtract(projected_m3, free_m3))
    return max_units, overflow_m3, []


def _expiry_ceiling(inp: AbsorptionEnvelopeInput) -> tuple[int | None, list[str]]:
    if inp.sku_eo_status in {"excess", "dead"}:
        return 0, []
    if (
        inp.daily_demand_units is None
        or inp.shelf_life_days is None
        or inp.daily_demand_units <= _ZERO
        or inp.shelf_life_days <= _ZERO
    ):
        missing: list[str] = []
        if inp.daily_demand_units is None or inp.daily_demand_units <= _ZERO:
            missing.append("daily_demand_units")
        if inp.shelf_life_days is None or inp.shelf_life_days <= _ZERO:
            missing.append("shelf_life_days")
        return None, missing
    max_units = int(
        EXACT_CTX.multiply(inp.daily_demand_units, inp.shelf_life_days).to_integral_value(rounding=ROUND_FLOOR)
    )
    return max_units, []


def _cash_ceiling(inp: AbsorptionEnvelopeInput) -> tuple[int | None, int, list[str]]:
    if inp.weekly_cash_cap_e6 is None:
        return None, 0, ["weekly_cash_cap_e6"]
    committed = inp.committed_weekly_outflow_e6 or 0
    avail_cash_e6 = max(0, inp.weekly_cash_cap_e6 - committed)
    max_units = avail_cash_e6 // inp.negotiated_unit_price_e6 if inp.negotiated_unit_price_e6 > 0 else None
    outflow_e6 = inp.negotiated_unit_price_e6 * inp.negotiated_qty
    overdraft_e6 = max(0, outflow_e6 - avail_cash_e6)
    return max_units, overdraft_e6, []


def _compute_internal_ceiling(inp: AbsorptionEnvelopeInput) -> InternalAbsorptionCeiling:
    max_space, overflow_m3, miss_space = _space_ceiling(inp)
    max_expiry, miss_expiry = _expiry_ceiling(inp)
    max_cash, cash_overdraft_e6, miss_cash = _cash_ceiling(inp)

    candidates = [
        (limit, dim)
        for limit, dim in (
            (max_space, "espacio_bodega_m3"),
            (max_expiry, "caducidad_absorcion"),
            (max_cash, "caja_semanal"),
        )
        if limit is not None
    ]
    if candidates:
        binding_units, binding_dim = min(candidates, key=lambda pair: pair[0])
        excess_units = max(0, inp.negotiated_qty - binding_units)
    else:
        binding_units, binding_dim, excess_units = None, "no_medido", 0

    spoilage_excess = max(0, inp.negotiated_qty - max_expiry) if max_expiry is not None else 0
    runway_gap: Decimal | None = None
    if inp.runway_days is not None and inp.measured_lead_time_p90_days is not None:
        runway_gap = max(_ZERO, EXACT_CTX.subtract(inp.measured_lead_time_p90_days, inp.runway_days))

    unmeasured = tuple(dict.fromkeys([*miss_space, *miss_expiry, *miss_cash]))
    return InternalAbsorptionCeiling(
        max_units_by_space=max_space,
        max_units_by_expiry=max_expiry,
        max_units_by_cash=max_cash,
        binding_ceiling_units=binding_units,
        binding_dimension=binding_dim,
        negotiated_qty=inp.negotiated_qty,
        excess_units_over_ceiling=excess_units,
        overflow_m3=overflow_m3,
        cash_overdraft_e6=cash_overdraft_e6,
        spoilage_excess_units=spoilage_excess,
        runway_gap_days=runway_gap,
        unmeasured_internal_dimensions=unmeasured,
    )


def _space_overflow_costs(
    inp: AbsorptionEnvelopeInput,
    ceiling: InternalAbsorptionCeiling,
    rates: ExternalCapacityRates,
) -> tuple[list[ExternalCostLineItem], list[str]]:
    if ceiling.overflow_m3 is None or ceiling.overflow_m3 <= _ZERO:
        return [], []
    items: list[ExternalCostLineItem] = []
    missing: list[str] = []
    over_m3 = ceiling.overflow_m3

    if rates.storage_3pl_m3_day_e6 is not None and rates.storage_days is not None:
        storage_e6 = decimal_to_e6(
            EXACT_CTX.multiply(
                EXACT_CTX.multiply(over_m3, Decimal(rates.storage_days)),
                e6_to_decimal(rates.storage_3pl_m3_day_e6),
            )
        )
        items.append(
            ExternalCostLineItem(
                code="arriendo_3pl",
                label="Arriendo bodega externa (3PL)",
                driver_law="L3_ESPACIO_M3",
                amount_e6=storage_e6,
                formula_detail=(
                    f"{over_m3:.2f} m3 x {rates.storage_days} d x "
                    f"{fmt_usd_e6(rates.storage_3pl_m3_day_e6)}/m3-d"
                ),
            )
        )
    else:
        missing.append("storage_3pl_m3_day_e6/storage_days")

    if rates.double_freight_per_m3_e6 is not None:
        freight_e6 = decimal_to_e6(EXACT_CTX.multiply(over_m3, e6_to_decimal(rates.double_freight_per_m3_e6)))
        items.append(
            ExternalCostLineItem(
                code="doble_flete_traslado",
                label="Doble flete (planta <-> bodega externa 3PL)",
                driver_law="L3_ESPACIO_M3",
                amount_e6=freight_e6,
                formula_detail=f"{over_m3:.2f} m3 x {fmt_usd_e6(rates.double_freight_per_m3_e6)}/m3",
            )
        )
    else:
        missing.append("double_freight_per_m3_e6")

    if rates.handling_in_out_per_m3_e6 is not None:
        handling_e6 = decimal_to_e6(EXACT_CTX.multiply(over_m3, e6_to_decimal(rates.handling_in_out_per_m3_e6)))
        items.append(
            ExternalCostLineItem(
                code="manipulacion_in_out_3pl",
                label="Recepcion, estiba y despacho externo (in/out 3PL)",
                driver_law="L3_ESPACIO_M3",
                amount_e6=handling_e6,
                formula_detail=f"{over_m3:.2f} m3 x {fmt_usd_e6(rates.handling_in_out_per_m3_e6)}/m3",
            )
        )
    else:
        missing.append("handling_in_out_per_m3_e6")

    if rates.insurance_and_shrink_pct is not None and ceiling.max_units_by_space is not None:
        overflow_units = max(0, inp.negotiated_qty - ceiling.max_units_by_space)
        ins_e6 = decimal_to_e6(
            EXACT_CTX.multiply(
                EXACT_CTX.multiply(Decimal(overflow_units), e6_to_decimal(inp.negotiated_unit_price_e6)),
                rates.insurance_and_shrink_pct,
            )
        )
        items.append(
            ExternalCostLineItem(
                code="seguro_y_merma_traslado",
                label="Seguro adicional y merma por doble manipuleo",
                driver_law="L3_ESPACIO_M3",
                amount_e6=ins_e6,
                formula_detail=(
                    f"{overflow_units} u x {fmt_usd_e6(inp.negotiated_unit_price_e6)} "
                    f"x {rates.insurance_and_shrink_pct:.2%}"
                ),
            )
        )
    else:
        missing.append("insurance_and_shrink_pct")
    return items, missing


def _non_space_out_of_margin_costs(
    inp: AbsorptionEnvelopeInput,
    ceiling: InternalAbsorptionCeiling,
    rates: ExternalCapacityRates,
) -> tuple[list[ExternalCostLineItem], list[str]]:
    items: list[ExternalCostLineItem] = []
    missing: list[str] = []

    if ceiling.spoilage_excess_units > 0:
        spoil_e6 = ceiling.spoilage_excess_units * inp.negotiated_unit_price_e6
        items.append(
            ExternalCostLineItem(
                code="merma_vencimiento",
                label="Perdida por vencimiento / obsolescencia (bodega externa NO evita caducidad)",
                driver_law="L4_ABSORCION_ENTROPIA",
                amount_e6=spoil_e6,
                formula_detail=(
                    f"{ceiling.spoilage_excess_units} u sobre vida util x "
                    f"{fmt_usd_e6(inp.negotiated_unit_price_e6)}"
                ),
            )
        )

    if ceiling.cash_overdraft_e6 > 0:
        if rates.short_term_credit_annual_rate is not None and rates.financing_bridge_days is not None:
            ratio = EXACT_CTX.divide(Decimal(rates.financing_bridge_days), _DAYS_YEAR)
            fin_e6 = decimal_to_e6(
                EXACT_CTX.multiply(
                    EXACT_CTX.multiply(e6_to_decimal(ceiling.cash_overdraft_e6), rates.short_term_credit_annual_rate),
                    ratio,
                )
            )
            items.append(
                ExternalCostLineItem(
                    code="costo_financiero_puente",
                    label="Costo financiero puente por sobregiro de caja semanal",
                    driver_law="L6_CAJA_SEMANAL",
                    amount_e6=fin_e6,
                    formula_detail=(
                        f"{fmt_usd_e6(ceiling.cash_overdraft_e6)} x "
                        f"{rates.short_term_credit_annual_rate:.1%} anual ({rates.financing_bridge_days}d)"
                    ),
                )
            )
        else:
            missing.append("short_term_credit_annual_rate/financing_bridge_days")

    if inp.dock_pressure_b is not None and inp.dock_pressure_b >= _DOCK_CRITICAL:
        if rates.overtime_shift_cost_e6 is not None:
            items.append(
                ExternalCostLineItem(
                    code="turno_extra_muelle",
                    label="Horas extra / turno adicional de descarga por saturacion de muelle",
                    driver_law="L5_COLAS_BYPASS",
                    amount_e6=rates.overtime_shift_cost_e6,
                    formula_detail=f"Presion de muelle B={inp.dock_pressure_b:.2f} >= 0.80",
                )
            )
        else:
            missing.append("overtime_shift_cost_e6")

    if ceiling.runway_gap_days is not None and ceiling.runway_gap_days > _ZERO:
        if inp.daily_demand_units is not None and inp.unit_margin_e6 is not None:
            risk_e6 = decimal_to_e6(
                EXACT_CTX.multiply(
                    EXACT_CTX.multiply(ceiling.runway_gap_days, inp.daily_demand_units),
                    e6_to_decimal(inp.unit_margin_e6),
                )
            )
            items.append(
                ExternalCostLineItem(
                    code="margen_en_riesgo_quiebre",
                    label="Margen en riesgo por hueco entre cobertura y plazo real P90",
                    driver_law="L2_TIEMPO_COBERTURA",
                    amount_e6=risk_e6,
                    formula_detail=(
                        f"{ceiling.runway_gap_days:.1f}d x {inp.daily_demand_units:.1f} u/d "
                        f"x {fmt_usd_e6(inp.unit_margin_e6)}"
                    ),
                )
            )
        else:
            missing.append("unit_margin_e6/daily_demand_units")
    return items, missing


def _pct_str(num_e6: int, denom_e6: int) -> str | None:
    if denom_e6 <= 0:
        return None
    pct = EXACT_CTX.divide(EXACT_CTX.multiply(Decimal(num_e6), Decimal("100")), Decimal(denom_e6))
    return f"{pct.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}%"


def _build_counterfactuals(
    inp: AbsorptionEnvelopeInput,
    ceiling: InternalAbsorptionCeiling,
    rates: ExternalCapacityRates,
    total_external_e6: int,
    missing_rates: tuple[str, ...],
) -> tuple[CounterfactualOption, ...]:
    internal_qty = (
        min(inp.negotiated_qty, ceiling.binding_ceiling_units)
        if ceiling.binding_ceiling_units is not None
        else inp.negotiated_qty
    )
    int_unit = inp.negotiated_unit_price_e6 if internal_qty == inp.negotiated_qty else inp.baseline_unit_price_e6
    int_gross = internal_qty * int_unit

    ext_gross = inp.negotiated_qty * inp.negotiated_unit_price_e6
    ext_feasible = (
        not missing_rates
        and ceiling.spoilage_excess_units == 0
        and inp.sku_eo_status not in {"excess", "dead"}
    )

    waves = rates.planned_staggered_waves
    wave_qty = (inp.negotiated_qty + waves - 1) // waves if inp.negotiated_qty > 0 else 0
    stagger_price = (
        rates.staggered_unit_price_e6
        if rates.staggered_unit_price_e6 is not None
        else inp.baseline_unit_price_e6
    )
    stag_gross = inp.negotiated_qty * stagger_price
    stag_extra = (rates.extra_admin_freight_per_wave_e6 or 0) * (waves - 1)
    stag_feasible = (
        ceiling.binding_ceiling_units is None or wave_qty <= ceiling.binding_ceiling_units
    ) and inp.sku_eo_status not in {"excess", "dead"}

    return (
        CounterfactualOption(
            option_id="solo_techo_interno",
            label=f"Comprar dentro de techo interno ({internal_qty} u)",
            qty=internal_qty,
            gross_purchase_e6=int_gross,
            extra_margin_cost_e6=0,
            total_effective_cost_e6=int_gross,
            feasible=internal_qty > 0,
            note="Cero sobrecostos externos; respeta 100% la absorcion interna sin arriendo 3PL.",
        ),
        CounterfactualOption(
            option_id="lote_con_capacidad_externa",
            label=f"Aceptar lote negociado ({inp.negotiated_qty} u) saliendo de margen",
            qty=inp.negotiated_qty,
            gross_purchase_e6=ext_gross,
            extra_margin_cost_e6=total_external_e6,
            total_effective_cost_e6=ext_gross + total_external_e6,
            feasible=ext_feasible,
            note=(
                f"Suma {fmt_usd_e6(total_external_e6)} en costos externos."
                if not missing_rates
                else f"Faltan tarifas externas por cotizar: {', '.join(missing_rates)}."
            ),
        ),
        CounterfactualOption(
            option_id="entregas_escalonadas_blanket_po",
            label=f"Negociar orden marco en {waves} olas de ~{wave_qty} u",
            qty=inp.negotiated_qty,
            gross_purchase_e6=stag_gross,
            extra_margin_cost_e6=stag_extra,
            total_effective_cost_e6=stag_gross + stag_extra,
            feasible=stag_feasible,
            note="Mantiene volumen anual sin desbordar bodega, caja ni caducidad en una sola recepcion.",
        ),
    )


def _decide_band_and_warning(
    inp: AbsorptionEnvelopeInput,
    ceiling: InternalAbsorptionCeiling,
    gross_savings_e6: int,
    total_external_e6: int,
    net_benefit_e6: int,
    missing_rates: tuple[str, ...],
    breakeven_pct: str | None,
) -> tuple[AdvisoryBand, bool, bool, str, str]:
    dock_hot = inp.dock_pressure_b is not None and inp.dock_pressure_b >= _DOCK_CRITICAL
    out_of_margin = (
        ceiling.excess_units_over_ceiling > 0
        or ceiling.cash_overdraft_e6 > 0
        or ceiling.spoilage_excess_units > 0
        or dock_hot
    )
    if not out_of_margin:
        if ceiling.unmeasured_internal_dimensions or missing_rates:
            joined = ", ".join((*ceiling.unmeasured_internal_dimensions, *missing_rates))
            msg = (
                f"PRECAUCION: faltan mediciones internas o tarifas ({joined}); "
                "el sistema no certifica absorcion verde sin datos completos."
            )
            return (
                "AMARILLO_REQUIERE_CAPACIDAD_EXTERNA_CON_COSTO",
                False,
                False,
                msg,
                "Completar mediciones faltantes antes de cerrar lote.",
            )
        msg = (
            f"DENTRO DE MARGEN: el lote de {inp.negotiated_qty} u cabe integro bajo el techo "
            f"({ceiling.binding_ceiling_units} u por {ceiling.binding_dimension}) sin costos externos."
        )
        return "VERDE_ABSORBIBLE_INTERNO", False, True, msg, "Proceder a revision T15 dentro de capacidad interna."

    ceiling_txt = (
        f"{ceiling.binding_ceiling_units} u ({ceiling.binding_dimension})"
        if ceiling.binding_ceiling_units is not None
        else "no determinado"
    )
    if (
        ceiling.spoilage_excess_units > 0
        or inp.sku_eo_status in {"excess", "dead"}
        or (not missing_rates and net_benefit_e6 <= 0)
    ):
        msg = (
            f"ALERTA CRITICA FUERA DE MARGEN: lo negociado ({inp.negotiated_qty} u) "
            f"desborda el techo interno de {ceiling_txt}. Salir a capacidad externa o absorber el exceso "
            f"cuesta {fmt_usd_e6(total_external_e6)} frente a un ahorro nominal de "
            f"{fmt_usd_e6(gross_savings_e6)} (resultado neto: {fmt_usd_e6(net_benefit_e6)}). "
            "Arrendar bodega externa NO evita vencimiento biologico ni destruccion de valor."
        )
        return (
            "ROJO_DESTRUYE_VALOR_FUERA_DE_MARGEN",
            True,
            False,
            msg,
            "Vetar lote unico; exigir entregas escalonadas (blanket PO) o reducir cantidad al techo.",
        )

    be_txt = (
        f" Se requiere >= {breakeven_pct} de descuento solo para empatar el sobrecosto externo."
        if breakeven_pct
        else ""
    )
    if missing_rates:
        msg = (
            f"DESBORDE EXTERNO SIN COTIZAR: {inp.negotiated_qty} u excede el techo interno de {ceiling_txt} "
            f"(exceso={ceiling.excess_units_over_ceiling} u). Faltan tarifas externas "
            f"({', '.join(missing_rates)}) para autorizar 3PL/puente financiero."
        )
        return (
            "AMARILLO_REQUIERE_CAPACIDAD_EXTERNA_CON_COSTO",
            True,
            False,
            msg,
            "Cotizar bodega 3PL, doble flete y tasa puente o dividir en entregas escalonadas.",
        )

    msg = (
        f"VIABLE SOLO CONTRATANDO CAPACIDAD EXTERNA: {inp.negotiated_qty} u supera el techo interno "
        f"({ceiling_txt}). Operar fuera de margen incurre en {fmt_usd_e6(total_external_e6)} adicionales "
        f"(ahorro bruto {fmt_usd_e6(gross_savings_e6)}, beneficio neto {fmt_usd_e6(net_benefit_e6)}).{be_txt}"
    )
    return (
        "AMARILLO_REQUIERE_CAPACIDAD_EXTERNA_CON_COSTO",
        True,
        True,
        msg,
        "Exigir comparacion 3PL vs. entregas escalonadas antes de firmar T15.",
    )


def apply_costura_alerts_to_text(
    warning: str,
    action: str,
    alerts: Sequence[str],
) -> tuple[str, str]:
    """Incorpora alertas concretas de Costura P2P al aviso enfatico y accion recomendada."""
    if not alerts:
        return warning, action
    alert_block = f" [ALERTAS COSTURA P2P: {' | '.join(alerts)}]"
    next_warning = warning if alert_block in warning else f"{warning}{alert_block}"
    action_note = " Resolver alertas P2P de Costura antes de comprometer orden."
    next_action = action if action_note in action else f"{action}{action_note}"
    return next_warning, next_action


def evaluate_out_of_margin_advisory(
    inp: AbsorptionEnvelopeInput,
    rates: ExternalCapacityRates | None = None,
) -> OutOfMarginAdvisory:
    """Calcula techo interno exacto y aviso enfático con costos de capacidad externa."""
    eff_rates = rates or ExternalCapacityRates()
    ceiling = _compute_internal_ceiling(inp)

    space_items, miss_space = _space_overflow_costs(inp, ceiling, eff_rates)
    other_items, miss_other = _non_space_out_of_margin_costs(inp, ceiling, eff_rates)
    breakdown = tuple([*space_items, *other_items])
    missing_rates = tuple(dict.fromkeys([*miss_space, *miss_other]))

    total_external_e6 = sum(item.amount_e6 for item in breakdown)
    independent_sum = 0
    for item in breakdown:
        independent_sum += item.amount_e6
    conservation_delta_e6 = total_external_e6 - independent_sum

    gross_savings_e6 = (inp.baseline_unit_price_e6 - inp.negotiated_unit_price_e6) * inp.negotiated_qty
    net_benefit_e6 = gross_savings_e6 - total_external_e6
    baseline_total_e6 = inp.baseline_unit_price_e6 * inp.negotiated_qty
    offered_pct = _pct_str(gross_savings_e6, baseline_total_e6)
    breakeven_pct = _pct_str(total_external_e6, baseline_total_e6) if total_external_e6 > 0 else "0.00%"

    band, req_ext, ext_viable, warning, rec_action = _decide_band_and_warning(
        inp, ceiling, gross_savings_e6, total_external_e6, net_benefit_e6, missing_rates, breakeven_pct
    )
    costura_alerts = format_costura_p2p_alerts(inp.costura_p2p_findings)
    warning, rec_action = apply_costura_alerts_to_text(warning, rec_action, costura_alerts)
    counterfactuals = _build_counterfactuals(inp, ceiling, eff_rates, total_external_e6, missing_rates)

    return OutOfMarginAdvisory(
        sku=inp.sku,
        band=band,
        requires_external_capacity=req_ext,
        external_solution_viable=ext_viable,
        ceiling=ceiling,
        gross_discount_savings_e6=gross_savings_e6,
        total_known_external_costs_e6=total_external_e6,
        conservation_delta_e6=conservation_delta_e6,
        net_benefit_vs_baseline_e6=net_benefit_e6,
        breakeven_discount_pct=breakeven_pct,
        offered_discount_pct=offered_pct,
        cost_breakdown=breakdown,
        unmeasured_external_tariffs=missing_rates,
        counterfactuals=counterfactuals,
        emphatic_warning=warning,
        recommended_action=rec_action,
        costura_p2p_alerts=costura_alerts,
    )
