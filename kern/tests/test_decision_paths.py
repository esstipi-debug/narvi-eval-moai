import pytest

from src.decision_options import Objective, Scenario
from src.decision_paths import compra_paths, liquidar_paths, rank_paths


def test_rank_paths_orders_measured_and_appends_unmeasured_last():
    measured = [Scenario("A", "a", {"costo": 10.0}, action="x:a"),
                Scenario("B", "b", {"costo": 5.0}, action="x:b")]
    unmeasured = [Scenario("C", "No medido: falta X", {}, action="status_quo:c")]
    opts = rank_paths(measured, [Objective("costo")], unmeasured)
    assert [o.label for o in opts] == ["B", "A", "C"]
    assert opts[0].recommended is True
    assert opts[2].score == 0.0 and opts[2].recommended is False


def test_rank_paths_needs_a_measured_path():
    with pytest.raises(ValueError):
        rank_paths([], [Objective("costo")], [Scenario("C", "c", {})])


BASE = dict(inventario_actual_valor=100000, cogs_anual=400000, ventas_anual=600000,
            dio_objetivo_max=90)


def _by_action(opts):
    return {o.action: o for o in opts}


def test_compra_over_target_recommends_not_buying_when_lead_time_is_covered():
    opts = compra_paths(monto_compra=50000, lead_time_dias=30, **BASE)
    assert opts[0].action == "status_quo:purchase:none" and opts[0].recommended
    acts = _by_action(opts)
    assert "operator:purchase:approve" in acts
    assert "purchase:cap" not in acts          # tope sano = $0: no duplica "No comprar"


def test_compra_without_lead_time_marks_not_buying_unmeasured():
    opts = compra_paths(monto_compra=50000, lead_time_dias=None, **BASE)
    last = opts[-1]
    assert last.action == "status_quo:purchase:none"
    assert last.recommended is False and last.score == 0.0
    assert "No medido" in last.summary
    assert "Margen en riesgo no medido" in last.tradeoffs
    assert opts[0].action == "purchase:stagger"


def test_compra_without_lead_time_healthy_purchase_recommends_operator_move():
    # Sin plazo solo cuenta el exceso de DIO: dentro del objetivo nada le gana a tu jugada.
    opts = compra_paths(monto_compra=30000, inventario_actual_valor=20000, cogs_anual=400000,
                        ventas_anual=600000, dio_objetivo_max=90, lead_time_dias=None)
    assert opts[0].action == "operator:purchase:approve" and opts[0].recommended


def test_compra_without_lead_time_tight_purchase_recommends_healthy_cap():
    # Tope sano ~$12,000: tu jugada (20,000) pasa el objetivo; el tope y escalonar no.
    opts = compra_paths(monto_compra=20000, inventario_actual_valor=86630, cogs_anual=400000,
                        ventas_anual=600000, dio_objetivo_max=90, lead_time_dias=None)
    assert opts[0].action == "purchase:cap" and opts[0].recommended


def test_compra_cap_is_not_beaten_by_float_noise():
    # Con estos numeros el DIO del tope sale 120 + 1.4e-14 en coma flotante; sin
    # redondeo, escalonar le ganaria al tope por ruido.
    opts = compra_paths(monto_compra=20_000_000, inventario_actual_valor=5323248.065481806,
                        cogs_anual=54317699.41578555, ventas_anual=80_000_000,
                        dio_objetivo_max=120, lead_time_dias=None)
    assert opts[0].action == "purchase:cap"


def test_compra_low_stock_shows_cost_of_not_buying():
    opts = compra_paths(monto_compra=30000, inventario_actual_valor=20000, cogs_anual=400000,
                        ventas_anual=600000, dio_objetivo_max=90, lead_time_dias=60)
    assert opts[0].action == "operator:purchase:approve"
    nada = _by_action(opts)["status_quo:purchase:none"]
    assert "Margen en riesgo $22,877" in nada.tradeoffs   # (60 - 18,25) d x $547,95/d


def test_compra_negative_gross_margin_never_negative_risk():
    opts = compra_paths(monto_compra=1000, inventario_actual_valor=1000, cogs_anual=400000,
                        ventas_anual=300000, dio_objetivo_max=90, lead_time_dias=60)
    nada = _by_action(opts)["status_quo:purchase:none"]
    assert "Margen en riesgo $0" in nada.tradeoffs


LIQ = dict(unidades_excedente=100, costo_unitario=20, precio_liquidacion=35,
           piso_recuperacion=8)


def test_liquidar_hold_unmeasured_with_only_one_input():
    opts = liquidar_paths(precio_propuesto=None, holding_rate_anual=0.25,
                          meses_retencion=None, **LIQ)
    last = opts[-1]
    assert last.action == "status_quo:liquidate:hold"
    assert last.recommended is False and "No medido" in last.summary


def test_liquidar_operator_price_ranked_with_its_numbers():
    opts = liquidar_paths(precio_propuesto=30, holding_rate_anual=0.25,
                          meses_retencion=6, **LIQ)
    assert opts[0].action == "liquidate:markdown" and opts[0].recommended
    tu = next(o for o in opts if o.action == "operator:liquidate:price")
    assert "Cash liberado $3,000" in tu.tradeoffs
    hold = next(o for o in opts if o.action == "status_quo:liquidate:hold")
    assert "Costo de retener $250" in hold.tradeoffs


def test_liquidar_operator_price_below_floor_is_flagged():
    opts = liquidar_paths(precio_propuesto=5, holding_rate_anual=None,
                          meses_retencion=None, **LIQ)
    tu = next(o for o in opts if o.action == "operator:liquidate:price")
    assert "debajo del piso" in tu.tradeoffs


def test_liquidar_operator_price_above_engine_carries_sell_all_note():
    arriba = liquidar_paths(precio_propuesto=45, holding_rate_anual=None,
                            meses_retencion=None, **LIQ)
    tu = next(o for o in arriba if o.action == "operator:liquidate:price")
    assert tu.recommended is False
    assert tu.score == 0.0
    assert arriba[0].action != "operator:liquidate:price"
    assert "No medido" in tu.tradeoffs
    assert "elasticidad" in tu.tradeoffs
    assert "supone que se vende todo a ese precio" in tu.tradeoffs
    igual = liquidar_paths(precio_propuesto=35, holding_rate_anual=None,
                           meses_retencion=None, **LIQ)
    tu = next(o for o in igual if o.action == "operator:liquidate:price")
    assert "supone" not in tu.tradeoffs


def test_compra_cap_under_half_a_peso_is_not_offered():
    # Tope sano de $0.14: se mostraria "Comprar hasta $0" junto a "No comprar".
    opts = compra_paths(monto_compra=50000, inventario_actual_valor=98630, cogs_anual=400000,
                        ventas_anual=600000, dio_objetivo_max=90, lead_time_dias=30)
    assert "purchase:cap" not in _by_action(opts)


def test_liquidar_hold_names_only_the_missing_input():
    solo_tasa = liquidar_paths(precio_propuesto=None, holding_rate_anual=0.25,
                               meses_retencion=None, **LIQ)
    assert solo_tasa[-1].summary == "No medido: faltan los meses de retencion."
    solo_meses = liquidar_paths(precio_propuesto=None, holding_rate_anual=None,
                                meses_retencion=6, **LIQ)
    assert solo_meses[-1].summary == "No medido: falta la tasa anual de mantener."


def test_liquidar_unit_prices_keep_their_cents():
    opts = liquidar_paths(unidades_excedente=1000, costo_unitario=0.10, precio_liquidacion=0.15,
                          piso_recuperacion=0.04, precio_propuesto=0.20,
                          holding_rate_anual=None, meses_retencion=None)
    labels = {o.action: o.label for o in opts}
    assert labels["liquidate:markdown"] == "Liquidar a $0.15"
    assert labels["operator:liquidate:price"] == "Tu jugada: liquidar a $0.20"
    enteros = liquidar_paths(precio_propuesto=None, holding_rate_anual=None,
                             meses_retencion=None, **LIQ)
    assert enteros[0].label == "Liquidar a $35"
