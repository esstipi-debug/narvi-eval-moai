"""Tests for src/decision_support.py — guardrail calculators vs known numbers + the
never-dead-end invariant (every card hands back >=2 ranked options, exactly one
recommended)."""

import pytest

from src import decision_support as ds

ALL_CARDS = "all_cards"


def _make_one_of_each():
    """One representative card from each calculator (healthy/green inputs)."""
    return [
        ds.viabilidad_operativa(entrada_unidades_dia=400, salida_unidades_dia=400,
                                num_operarios=5, unidades_hora_operario=25, horas_turno=8),
        ds.negociacion_proveedor(costo_unitario=60, precio_venta=100, margen_minimo_pct=0.3,
                                 lead_time_actual_dias=7, demanda_std_dia=5),
        ds.cambiar_proveedor(actual_precio=10, actual_otif=0.95, actual_lead=5, actual_defectos=0.01,
                             alt_precio=12, alt_otif=0.85, alt_lead=8, alt_defectos=0.03),
        ds.niveles_inventario(demanda_media_periodo=100, demanda_std_periodo=20, lead_time_periodos=2,
                              nivel_servicio=0.95, costo_unitario=10, costo_ordenar=50,
                              holding_rate_anual=0.25),
        ds.aprobar_compra(monto_compra=5000, inventario_actual_valor=50000,
                          cogs_anual=400000, ventas_anual=600000),
        ds.liquidar_stock(unidades_excedente=100, costo_unitario=20, precio_actual=50),
    ]


# ---- the system-wide invariant ------------------------------------------------------
def test_every_card_offers_at_least_two_ranked_options_one_recommended():
    for card in _make_one_of_each():
        assert len(card.opciones) >= 2, card.titulo
        recommended = [o for o in card.opciones if o.recommended]
        assert len(recommended) == 1, f"{card.titulo}: {len(recommended)} recommended"


def test_every_card_serializes_and_has_required_shape():
    for card in _make_one_of_each():
        d = card.to_dict()
        assert set(d) == {"titulo", "veredicto", "guardrails", "opciones", "por_que", "cita", "supuestos"}
        assert d["veredicto"]["nivel"] in {ds.VERDE, ds.AMARILLO, ds.ROJO}
        assert len(d["guardrails"]) >= 1


# ---- 1. capacidad -------------------------------------------------------------------
def test_capacidad_verde_when_utilizacion_below_band():
    # carga 800/dia, capacidad 5*25*8 = 1000 -> utilizacion 80% -> verde
    card = ds.viabilidad_operativa(entrada_unidades_dia=400, salida_unidades_dia=400,
                                   num_operarios=5, unidades_hora_operario=25, horas_turno=8)
    assert card.veredicto.nivel == ds.VERDE
    util = next(g.valor for g in card.guardrails if g.etiqueta == "Utilizacion")
    assert util == "80%"


def test_capacidad_rojo_and_backlog_when_overloaded():
    # carga 1800/dia, capacidad 2*10*8 = 160 -> no factible
    card = ds.viabilidad_operativa(entrada_unidades_dia=900, salida_unidades_dia=900,
                                   num_operarios=2, unidades_hora_operario=10, horas_turno=8)
    assert card.veredicto.nivel == ds.ROJO
    backlog = next(g.valor for g in card.guardrails if g.etiqueta == "Backlog diario")
    assert "1,640" in backlog  # 1800 - 160


def test_capacidad_zero_load_raises_spanish():
    with pytest.raises(ValueError, match="al menos una unidad"):
        ds.viabilidad_operativa(entrada_unidades_dia=0, salida_unidades_dia=0,
                                num_operarios=1, unidades_hora_operario=1, horas_turno=1)


# ---- 2. negociacion -----------------------------------------------------------------
def test_negociacion_verde_with_room():
    # margen actual 40% >= minimo 30% + 5% -> verde; walk-away = 100*(1-0.3) = 70
    card = ds.negociacion_proveedor(costo_unitario=60, precio_venta=100,
                                    margen_minimo_pct=0.3, lead_time_actual_dias=7)
    assert card.veredicto.nivel == ds.VERDE
    walk = next(g.valor for g in card.guardrails if "walk-away" in g.etiqueta)
    assert walk == "$70"


def test_negociacion_rojo_below_minimum_margin():
    # margen actual 20% < minimo 30% -> rojo
    card = ds.negociacion_proveedor(costo_unitario=80, precio_venta=100,
                                    margen_minimo_pct=0.3, lead_time_actual_dias=7)
    assert card.veredicto.nivel == ds.ROJO


def test_negociacion_delta_ss_matches_sqrt_tau_without_lead_time_variability():
    """Back-compat: sigma_L = 0 must reproduce the plain z * sigma_d * sqrt(tau) delta."""
    from src.safety_stock import service_level_factor
    card = ds.negociacion_proveedor(costo_unitario=60, precio_venta=100, margen_minimo_pct=0.3,
                                    lead_time_actual_dias=7, demanda_std_dia=5, nivel_servicio=0.95)
    z = service_level_factor(0.95)
    esperado = z * 5 * (8**0.5 - 7**0.5)
    assert card.supuestos["delta_ss_por_dia_extra"] == pytest.approx(esperado)


def _estable_vs_variable():
    base = dict(costo_unitario=60, precio_venta=100, margen_minimo_pct=0.3,
                lead_time_actual_dias=7, demanda_std_dia=5, demanda_media_dia=100)
    return (ds.negociacion_proveedor(**base),
            ds.negociacion_proveedor(**base, lead_time_std_dias=2))


def test_negociacion_lead_time_variability_raises_the_safety_stock_level():
    """sigma_L^2 * mu_d^2 dominates the risk period: an unreliable plazo costs stock."""
    estable, variable = _estable_vs_variable()
    assert (variable.supuestos["safety_stock_actual_u"]
            > 10 * estable.supuestos["safety_stock_actual_u"])


def test_negociacion_lead_time_variability_flattens_the_marginal_day():
    """Counter-intuitive but correct: sigma_L^2 * mu_d^2 is CONSTANT in L, so it flattens
    sqrt(L * sigma_d^2 + C) and one more day matters LESS at the margin. The lever moves
    from 'shorten the plazo' to 'make it reliable' -- which is what the card must say."""
    estable, variable = _estable_vs_variable()
    assert (variable.supuestos["delta_ss_por_dia_extra"]
            < estable.supuestos["delta_ss_por_dia_extra"])


def test_negociacion_flags_reliability_as_the_lever_when_lead_time_dominates():
    estable, variable = _estable_vs_variable()
    assert variable.supuestos["share_varianza_plazo"] > 0.5
    assert estable.supuestos["share_varianza_plazo"] == 0.0
    etiquetas = [g.etiqueta for g in variable.guardrails]
    assert any("Confiabilidad" in e for e in etiquetas)


def test_negociacion_lead_time_std_without_mean_demand_raises():
    """sigma_L only bites through mu_d -- refuse to accept an input that would be inert."""
    with pytest.raises(ValueError, match="demanda media diaria"):
        ds.negociacion_proveedor(costo_unitario=60, precio_venta=100, margen_minimo_pct=0.3,
                                 lead_time_actual_dias=7, demanda_std_dia=5, lead_time_std_dias=2)


def test_negociacion_negative_lead_time_std_raises():
    with pytest.raises(ValueError, match="no puede ser negativa"):
        ds.negociacion_proveedor(costo_unitario=60, precio_venta=100, margen_minimo_pct=0.3,
                                 lead_time_actual_dias=7, demanda_std_dia=5,
                                 demanda_media_dia=100, lead_time_std_dias=-1)


# ---- 3. cambiar de proveedor --------------------------------------------------------
def test_proveedor_recommends_dominant_incumbent():
    # actual mejor en todo -> gana actual
    card = ds.cambiar_proveedor(actual_precio=10, actual_otif=0.95, actual_lead=5, actual_defectos=0.01,
                                alt_precio=14, alt_otif=0.80, alt_lead=9, alt_defectos=0.05)
    rec = next(g.valor for g in card.guardrails if g.etiqueta == "Recomendado")
    assert rec == "Actual"


# ---- 4. niveles de inventario -------------------------------------------------------
def test_inventario_rojo_below_safety_stock():
    card = ds.niveles_inventario(demanda_media_periodo=100, demanda_std_periodo=20,
                                 lead_time_periodos=2, nivel_servicio=0.95, costo_unitario=10,
                                 costo_ordenar=50, holding_rate_anual=0.25, stock_actual=10)
    assert card.veredicto.nivel == ds.ROJO


def test_inventario_verde_in_band():
    card = ds.niveles_inventario(demanda_media_periodo=100, demanda_std_periodo=20,
                                 lead_time_periodos=2, nivel_servicio=0.95, costo_unitario=10,
                                 costo_ordenar=50, holding_rate_anual=0.25, stock_actual=300)
    assert card.veredicto.nivel == ds.VERDE


# ---- 5. aprobar compra / liquidar ---------------------------------------------------
def test_compra_rojo_blows_dio_ceiling():
    card = ds.aprobar_compra(monto_compra=50000, inventario_actual_valor=100000,
                             cogs_anual=400000, ventas_anual=600000, dio_objetivo_max=90)
    assert card.veredicto.nivel == ds.ROJO
    cap = next(g.valor for g in card.guardrails if g.etiqueta == "Cuanto es sano comprar")
    assert cap == "$0"  # already over the healthy inventory level


def test_compra_monto_cero_is_rejected():
    with pytest.raises(ValueError, match="mayor que cero"):
        ds.aprobar_compra(monto_compra=0, inventario_actual_valor=100000,
                          cogs_anual=400000, ventas_anual=600000)


def test_liquidar_operator_price_above_current_is_rejected():
    with pytest.raises(ValueError, match="precio actual"):
        ds.liquidar_stock(unidades_excedente=100, costo_unitario=20, precio_actual=50,
                          precio_propuesto=500)


def test_compra_card_carries_operator_and_status_quo_paths():
    card = ds.aprobar_compra(monto_compra=50000, inventario_actual_valor=100000,
                             cogs_anual=400000, ventas_anual=600000, lead_time_dias=30)
    actions = [o.action for o in card.opciones]
    assert "operator:purchase:approve" in actions and "status_quo:purchase:none" in actions
    assert sum(o.recommended for o in card.opciones) == 1
    assert any(g.etiqueta == "Plazo de pago" for g in card.guardrails)


def test_liquidar_verde_recovers_cost():
    card = ds.liquidar_stock(unidades_excedente=100, costo_unitario=20, precio_actual=50)
    assert card.veredicto.nivel == ds.VERDE  # markdown 35 >= cost 20


def test_liquidar_guardrail_names_the_engine_price():
    # Con tu jugada en el ranking, el precio del motor ya no es "el recomendado".
    card = ds.liquidar_stock(unidades_excedente=100, costo_unitario=20, precio_actual=50)
    assert any(g.etiqueta == "Precio de liquidacion del motor" for g in card.guardrails)


def test_new_optional_inputs_reject_non_finite_numbers():
    with pytest.raises(ValueError, match="finite"):
        ds.aprobar_compra(monto_compra=5000, inventario_actual_valor=50000, cogs_anual=400000,
                          ventas_anual=600000, lead_time_dias=float("inf"))
    for campo in ("precio_propuesto", "holding_rate_anual", "meses_retencion"):
        with pytest.raises(ValueError, match="finite"):
            ds.liquidar_stock(unidades_excedente=100, costo_unitario=20, precio_actual=50,
                              **{campo: float("nan")})


def test_liquidar_guardrails_keep_unit_cents():
    card = ds.liquidar_stock(unidades_excedente=1000, costo_unitario=0.10, precio_actual=0.30)
    precios = {g.etiqueta: g.valor for g in card.guardrails}
    assert precios["Precio de liquidacion del motor"] == "$0.21"
    assert precios["Piso (valor de recuperacion)"] == "$0.04"


def test_liquidar_rojo_only_salvage():
    card = ds.liquidar_stock(unidades_excedente=100, costo_unitario=20, precio_actual=10,
                             valor_recuperacion_pct=0.4)
    assert card.veredicto.nivel == ds.ROJO  # markdown clamps to salvage floor (8)


# ---- 6. evaluar campana (Marketing x Operacion) -------------------------------------
def test_campana_con_quiebre_imputa_aereo_a_marketing():
    card = ds.evaluar_campana(
        unidades_campana=5000,
        dias_al_lanzamiento=28,
        en_estante=2600,
        en_camino=2000,
        eta_en_camino=21,
        reservado_contrato=600,
        plazo_normal=42,
        plazo_aereo=10,
        dias_campana=28,
        precio=100,
        costo_producto=55,
        flete_normal=5,
        pauta=60000,
        prima_aereo=30,
        sku="SKU-X",
    )
    assert card.veredicto.nivel == ds.AMARILLO
    assert card.supuestos["atp_disponible"] == pytest.approx(2000.0)
    assert card.supuestos["faltante_unidades"] == pytest.approx(1000.0)
    assert card.supuestos["aereo_debitado_marketing"] == pytest.approx(30000.0)
    assert card.supuestos["ledger_balanceado"] is True
    assert card.supuestos["margen_conservado"] is True
    assert len(card.opciones) == 3
    assert sum(o.recommended for o in card.opciones) == 1
    actions = [o.action for o in card.opciones]
    assert any(a.startswith("status_quo:") for a in actions)
    assert any(a.startswith("operator:") for a in actions)


def test_campana_sin_quiebre_es_verde_sin_cargo_aereo():
    card = ds.evaluar_campana(
        unidades_campana=1000,
        dias_al_lanzamiento=14,
        en_estante=2000,
        reservado_contrato=500,
        pauta=5000,
    )
    assert card.veredicto.nivel == ds.VERDE
    assert card.supuestos["faltante_unidades"] == 0.0
    assert card.supuestos["aereo_debitado_marketing"] == 0.0
    assert len(card.opciones) >= 2
    assert sum(o.recommended for o in card.opciones) == 1


def test_campana_validaciones_en_espanol():
    with pytest.raises(ValueError, match="reservado_contrato"):
        ds.evaluar_campana(unidades_campana=100, dias_al_lanzamiento=7, en_estante=50, reservado_contrato=60)
    with pytest.raises(ValueError, match="precio debe superar"):
        ds.evaluar_campana(unidades_campana=100, dias_al_lanzamiento=7, en_estante=200,
                           precio=50, costo_producto=45, flete_normal=5)
    with pytest.raises(ValueError, match="finite"):
        ds.evaluar_campana(unidades_campana=float("nan"), dias_al_lanzamiento=7, en_estante=200)
