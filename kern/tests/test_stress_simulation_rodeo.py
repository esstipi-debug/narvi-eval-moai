"""Fraccion de decisiones que rodean la capa en la simulacion de 180 dias.

La tesis v2 de sincronizacion (pieza P7) dice que la capa se rodea si rodearla conviene. Hasta el
2026-11-08 ``src/stress_simulation.py`` suponia cumplimiento total: todo spot pasaba por la reserva
ATP, todo aereo de campana se planificaba y se cargaba a Marketing, todo markdown sugerido se
aplicaba. ``bypass_fraction`` es la fraccion de esas decisiones que se toman POR FUERA de la capa
(WhatsApp, planilla), y la decision rodeada sigue la regla del escenario sin gobierno.
"""

from __future__ import annotations

import math
from dataclasses import asdict

import pytest

from src.stress_simulation import StressSimulationConfig, run_stress_simulation

#: Semilla 42 medida ANTES de que existiera el parametro (``f707294``). Con ``bypass_fraction=0``
#: la simulacion tiene que seguir dando esto al centavo: es la promesa de "por omision, como hoy".
_UNGOVERNED_42 = {
    "gross_revenue": 2030897.0, "cogs": 1021846.0, "tier1_penalties": 45885.0,
    "expedite_freight_surcharges": 24200.0, "perishable_spoilage_losses": 16146.0,
    "net_operating_profit": 922820.0, "operating_margin_pct": 45.44,
    "tier1_sla_service_level": 87.25, "perishable_spoilage_units": 807.3,
}
_GOVERNED_42 = {
    "gross_revenue": 2039253.9, "cogs": 1036234.4, "tier1_penalties": 3000.0,
    "expedite_freight_surcharges": 17424.0, "perishable_spoilage_losses": 234.45,
    "net_operating_profit": 982361.05, "operating_margin_pct": 48.17,
    "tier1_sla_service_level": 99.17, "perishable_spoilage_units": 11.7,
}


def _corrida(seed: int, f: float):
    return run_stress_simulation(StressSimulationConfig(random_seed=seed, bypass_fraction=f))


def _ventaja(res) -> float:
    return res.governed.net_operating_profit - res.ungoverned.net_operating_profit


def test_sin_rodeo_reproduce_los_valores_de_hoy():
    res = _corrida(42, 0.0)

    assert asdict(res.ungoverned) == _UNGOVERNED_42
    assert asdict(res.governed) == _GOVERNED_42
    assert res.profit_delta == 59541.05
    assert res.bypass_fraction == 0.0
    assert res.realized_bypass_fraction == 0.0
    # Nadie rodeo: no hay fill de rodeo que medir, y eso no es un fill de cero.
    assert res.spot_fill_bypass is None
    assert 0.0 < res.spot_fill_compliant <= 1.0


def test_el_valor_por_omision_es_sin_rodeo():
    assert StressSimulationConfig().bypass_fraction == 0.0
    assert asdict(run_stress_simulation(StressSimulationConfig()).governed) == _GOVERNED_42


@pytest.mark.parametrize("seed", [42, 1000])
def test_rodeo_total_iguala_al_sin_gobierno(seed):
    """Si todas las decisiones se toman por fuera, la capa no hace nada: gobernado == sin gobierno."""
    res = _corrida(seed, 1.0)

    assert asdict(res.governed) == asdict(res.ungoverned)
    assert res.profit_delta == 0.0
    assert res.realized_bypass_fraction == 1.0
    assert res.spot_fill_compliant is None


@pytest.mark.parametrize("bad", [-0.1, 1.5, 30.0, math.nan, math.inf])
def test_fraccion_fuera_de_rango_falla(bad):
    """30 por "30 %" tiene que fallar, no recortarse a 1: recortar cambiaria la pregunta en silencio."""
    with pytest.raises(ValueError, match="bypass_fraction"):
        run_stress_simulation(StressSimulationConfig(bypass_fraction=bad))


def test_el_sin_gobierno_no_cambia_con_el_rodeo():
    """El sorteo del rodeo sale de un generador aparte: la demanda es la misma para toda fraccion."""
    base = asdict(_corrida(7, 0.0).ungoverned)

    for f in (0.5, 1.0):
        assert asdict(_corrida(7, f).ungoverned) == base


@pytest.mark.parametrize("seed", [42, 1000, 1001])
def test_rodeo_parcial_queda_entre_los_extremos(seed):
    ventaja = {f: _ventaja(_corrida(seed, f)) for f in (0.0, 0.5, 1.0)}

    assert ventaja[1.0] < ventaja[0.5] < ventaja[0.0]
    assert 0.4 <= _corrida(seed, 0.5).realized_bypass_fraction <= 0.6


def test_el_que_rodea_consigue_mas_fill_que_el_que_cumple():
    """El beneficio privado de rodear (la s de s > p*F): el spot rodeado no respeta la reserva."""
    res = _corrida(42, 0.5)

    assert res.spot_fill_bypass > res.spot_fill_compliant
