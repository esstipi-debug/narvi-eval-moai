"""El contraste de la firma de Campbell: no dispara donde no hay firma, la ve donde la
hay, y separa la estacionalidad legitima del maquillaje de cierre.

La distribucion nula se calcula EXACTA (convolucion de binomiales), y eso solo vale si es
la misma que la permutacion ponderada del pre-registro: hay un test que corre la
permutacion literal y exige que los dos p-valores coincidan dentro del error de Monte
Carlo. Los mundos limpios son FIJOS (semillas 0-39, disjuntas de la evaluacion): un
contraste valido dispara en ~5% de ellos por azar, asi que el test no exige cero sino un
techo que un contraste de tamano 0,05 supera con probabilidad < 1%.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from scipy.stats import binom

from src.diag_institucional.firma_campbell import (
    contrastar_campbell,
    distribucion_nula,
    p_valor_exacto,
    p_valor_permutacion,
    tamano_exacto,
    ventana_de_cierre,
)
from src.diag_institucional.registros import calendario_habil
from src.simworld.institucional import SUCIEDAD, ParametrosCampbell, ensuciar, generar_campbell

CAL = calendario_habil()
LIMPIOS_FIJOS = range(40)
#: P(Binomial(40, 0,05) >= 6) = 0,014: un contraste valido no llega aca por azar.
TECHO_DE_DISPAROS_LIMPIOS = 5


def _firma(params: ParametrosCampbell, semilla: int):
    actividad, ajustes, _ = generar_campbell(params, CAL, semilla)
    return contrastar_campbell(ajustes, actividad)


def test_ventana_de_cierre_son_los_ultimos_k_dias_habiles_de_cada_mes():
    marca = ventana_de_cierre(CAL.dias, 3)
    assert marca.sum() == 36
    enero = CAL.dias[CAL.periodos() == np.datetime64("2025-01")]
    assert list(enero[marca[: enero.size]]) == list(np.array(["2025-01-29", "2025-01-30", "2025-01-31"], dtype="datetime64[D]"))
    with pytest.raises(ValueError):
        ventana_de_cierre(CAL.dias, 0)


def test_distribucion_nula_exacta():
    pmf = distribucion_nula(np.array([20, 0, 15]), np.array([0.2, 0.9, 0.1]))
    assert pmf.sum() == pytest.approx(1.0)
    assert np.dot(np.arange(pmf.size), pmf) == pytest.approx(20 * 0.2 + 15 * 0.1)
    np.testing.assert_allclose(distribucion_nula(np.array([10]), np.array([0.3])), binom.pmf(np.arange(11), 10, 0.3))
    assert p_valor_exacto(np.array([10]), np.array([0.3]), 0) == 1.0
    assert p_valor_exacto(np.array([10]), np.array([0.3]), 11) == 0.0


def test_el_tamano_exacto_nunca_supera_alfa():
    ensayos = np.full(12, 22)
    probs = np.full(12, 3 / 21.75)
    tamano = tamano_exacto(ensayos, probs, 0.05)
    assert 0.03 < tamano <= 0.05


def test_no_dispara_en_mundos_limpios_fijos():
    disparos = [s for s in LIMPIOS_FIJOS if _firma(ParametrosCampbell(), s).normalizado.dispara]
    assert len(disparos) <= TECHO_DE_DISPAROS_LIMPIOS, disparos


def test_ve_la_firma_sembrada():
    assert _firma(ParametrosCampbell(concentracion=3.0), 0).normalizado.p_valor < 1e-6
    potencia = np.mean([_firma(ParametrosCampbell(concentracion=2.0), s).normalizado.dispara for s in range(20)])
    assert potencia >= 0.9


def test_normalizar_separa_la_estacionalidad_legitima_y_no_normalizar_no():
    firmas = [_firma(ParametrosCampbell(estacional=True), s) for s in LIMPIOS_FIJOS]
    assert sum(f.normalizado.dispara for f in firmas) <= TECHO_DE_DISPAROS_LIMPIOS
    assert np.mean([f.sin_normalizar.dispara for f in firmas]) > 0.5


def test_el_p_valor_exacto_es_el_de_la_permutacion_ponderada():
    actividad, ajustes, _ = generar_campbell(ParametrosCampbell(concentracion=1.25), CAL, 6)
    firma = contrastar_campbell(ajustes, actividad)
    for normalizado, exacto in ((True, firma.normalizado.p_valor), (False, firma.sin_normalizar.p_valor)):
        literal = p_valor_permutacion(ajustes, actividad, permutaciones=40_000, semilla=11, normalizado=normalizado)
        assert literal == pytest.approx(exacto, abs=0.012)  # ~4 errores estandar de Monte Carlo


def test_la_unidad_es_el_documento_y_el_archivo_sucio_se_lee_igual():
    actividad, ajustes, _ = generar_campbell(ParametrosCampbell(concentracion=1.5), CAL, 7)
    limpio = contrastar_campbell(ajustes, actividad)
    sucio = contrastar_campbell(
        ensuciar(ajustes, semilla=1, **SUCIEDAD["ajustes"]),
        ensuciar(actividad, semilla=2, **SUCIEDAD["actividad"]),
    )
    assert sucio.normalizado == limpio.normalizado
    assert sucio.sin_normalizar == limpio.sin_normalizar
    assert sucio.lectura_ajustes.duplicadas > 0


def test_un_ajuste_fuera_del_calendario_se_excluye_y_se_cuenta():
    actividad, ajustes, _ = generar_campbell(ParametrosCampbell(), CAL, 8)
    sabado = pd.DataFrame({"fecha_contable": ["2025-01-04"], "cantidad": [1.0], "valor": [5.0], "documento": ["AJU-X"]})
    firma = contrastar_campbell(pd.concat([ajustes, sabado], ignore_index=True), actividad)
    assert firma.ajustes_fuera_de_calendario == 1
    assert firma.normalizado == contrastar_campbell(ajustes, actividad).normalizado


def test_ajustes_exactamente_proporcionales_dan_r_uno():
    dias = CAL.dias[CAL.periodos() == np.datetime64("2025-03")]
    actividad = pd.DataFrame({"fecha": np.datetime_as_string(dias, unit="D"), "movimientos": 100})
    ajustes = pd.DataFrame(
        {
            "fecha_contable": np.datetime_as_string(np.repeat(dias, 2), unit="D"),
            "cantidad": 1.0,
            "valor": 1.0,
            "documento": [f"AJU-{i}" for i in range(2 * dias.size)],
        }
    )
    firma = contrastar_campbell(ajustes, actividad)
    assert firma.normalizado.r_agregado == pytest.approx(1.0)
    assert firma.periodos[0].r == pytest.approx(1.0)
    assert not firma.normalizado.dispara and firma.normalizado.p_valor > 0.4
