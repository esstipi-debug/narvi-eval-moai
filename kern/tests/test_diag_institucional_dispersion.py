"""La variante V2 del contraste de Campbell, para ajustes agrupados por dia.

Enmienda del 2026-10-30 al pre-registro (``5eff33c``): misma lectura, mismo
estadistico y misma normalizacion que el contraste pre-registrado (V1); solo cambia la
distribucion nula, de binomial a Beta-Binomial, con la forma kappa del efecto diario
estimada FUERA de la ventana de cierre. Lo que rompe cada grupo de tests:

- sin sobredispersion detectada V2 tiene que ser V1 p-valor por p-valor; si no, comparar
  las dos no aisla la nula;
- la nula tiene la media y la varianza del modelo, y con un cierre mas activo se ensancha
  por los dias efectivos; si no, el +50% legitimo de H3 volveria a disparar;
- kappa se recupera y no mira la ventana; si la mirara, una firma sembrada ensancharia su
  propia vara;
- la Beta-Binomial es la del modelo literal (factor gamma por dia y documentos repartidos
  multinomialmente), que se simula aca, sin el modulo;
- en mundos agrupados fijos no dispara de mas y sigue viendo la firma. Las semillas de
  este archivo son 100-299: disjuntas de las pruebas de V1 (< 40) y de la evaluacion de
  la enmienda (>= 1.000.000).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest
from scipy.stats import betabinom, binom

from src.diag_institucional.firma_campbell import contrastar_campbell, ventana_de_cierre
from src.diag_institucional.firma_campbell_dispersion import (
    KAPPA_MINIMA,
    contrastar_campbell_dispersion,
    dias_efectivos,
    distribucion_nula_beta_binomial,
)
from src.diag_institucional.registros import calendario_habil
from src.simworld.institucional import SUCIEDAD, ParametrosCampbell, ensuciar, generar_campbell

CAL = calendario_habil()
CIERRE = ventana_de_cierre(CAL.dias, 3)
#: P(Binomial(80; 0,05) >= 10) = 0,0065: una prueba de tamano 5% no llega aca por azar.
TECHO_DE_DISPAROS_AGRUPADOS = 9


def _tabla(dias: np.ndarray, por_dia: np.ndarray) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Actividad pareja (100 movimientos por dia) y ``por_dia[i]`` documentos el dia ``i``."""
    fechas = np.repeat(dias, por_dia)
    ajustes = pd.DataFrame(
        {
            "fecha_contable": np.datetime_as_string(fechas, unit="D"),
            "cantidad": 1.0,
            "valor": 1.0,
            "documento": [f"AJU-{i}" for i in range(fechas.size)],
        }
    )
    actividad = pd.DataFrame({"fecha": np.datetime_as_string(dias, unit="D"), "movimientos": 100})
    return ajustes, actividad


def _firma(params: ParametrosCampbell, semilla: int):
    actividad, ajustes, _ = generar_campbell(params, CAL, semilla)
    return contrastar_campbell_dispersion(ajustes, actividad)


# -- la nula --------------------------------------------------------------------------------


def test_sin_sobredispersion_detectada_es_el_contraste_pre_registrado():
    # un documento por dia fuera de la ventana con actividad pareja: Pearson da 0 exacto
    ajustes, actividad = _tabla(CAL.dias, np.where(CIERRE, 3, 1))
    firma = contrastar_campbell_dispersion(ajustes, actividad)
    assert firma.dispersion.kappa == math.inf and firma.dispersion.estimable
    assert firma.contraste == contrastar_campbell(ajustes, actividad).normalizado
    assert firma.contraste.p_valor < 1e-6


def test_la_nula_tiene_la_media_y_la_varianza_del_modelo():
    pmf = distribucion_nula_beta_binomial(
        np.array([20, 0, 15]), np.array([0.2, 0.5, 0.1]), np.array([20.0, 20.0, 10.0]), kappa=2.0
    )
    t = np.arange(pmf.size)
    media = float(np.dot(t, pmf))
    assert pmf.sum() == pytest.approx(1.0)
    assert media == pytest.approx(20 * 0.2 + 15 * 0.1)
    # sum N s (1-s) (1 + (N-1)/(kappa D + 1)), a mano
    assert float(np.dot((t - media) ** 2, pmf)) == pytest.approx(6.932926829268292, rel=1e-9)


def test_con_kappa_infinita_es_binomial_y_con_kappa_finita_agrega_una_dirichlet():
    np.testing.assert_allclose(
        distribucion_nula_beta_binomial(np.array([10]), np.array([0.3]), np.array([21.0]), kappa=math.inf),
        binom.pmf(np.arange(11), 10, 0.3),
    )
    # 21 dias parejos, ventana de 3, kappa 0,5: la ventana es Beta(0,5 * 3; 0,5 * 18)
    np.testing.assert_allclose(
        distribucion_nula_beta_binomial(np.array([22]), np.array([3 / 21]), np.array([21.0]), kappa=0.5),
        betabinom.pmf(np.arange(23), 22, 1.5, 9.0),
    )


def test_dias_efectivos_bajan_cuando_el_cierre_tiene_mas_actividad():
    cierre = np.zeros(20, dtype=bool)
    cierre[-3:] = True
    pareja = np.full(20, 100.0)
    assert dias_efectivos(pareja, cierre) == pytest.approx(20.0)
    alza = pareja.copy()
    alza[-3:] = 150.0
    assert dias_efectivos(alza, cierre) == pytest.approx(15.408333333333337)


def _nula_y_modelo_literal(estacional: bool, kappa: float = 1.0, simulaciones: int = 40_000):
    """La PMF de V2 con ``kappa`` fija, y ``T`` simulado con el modelo LITERAL, aca y sin el
    modulo: factor gamma por dia por actividad, y los N_m documentos del mes repartidos con
    esos pesos."""
    actividad, ajustes, _ = generar_campbell(ParametrosCampbell(estacional=estacional), CAL, 101)
    firma = contrastar_campbell_dispersion(ajustes, actividad)
    periodos = firma.pre_registrado.periodos
    pmf = distribucion_nula_beta_binomial(
        np.array([p.ajustes for p in periodos]),
        np.array([p.participacion_actividad for p in periodos]),
        np.array(firma.dias_efectivos),
        kappa=kappa,
    )
    rng = np.random.default_rng(102)
    movimientos = actividad["movimientos"].to_numpy(dtype=float)
    meses = CAL.dias.astype("datetime64[M]")
    total = np.zeros(simulaciones, dtype=np.int64)
    for periodo, mes in zip(periodos, np.unique(meses), strict=True):
        del_mes = meses == mes
        peso = rng.gamma(kappa, 1.0 / kappa, size=(simulaciones, int(del_mes.sum()))) * movimientos[del_mes]
        cuota_cierre = peso[:, CIERRE[del_mes]].sum(axis=1) / peso.sum(axis=1)
        total += rng.binomial(periodo.ajustes, cuota_cierre)
    return pmf, total


def _cola(pmf: np.ndarray, total: np.ndarray) -> tuple[float, float]:
    """Las dos colas en el percentil 95 de lo simulado: donde se decide."""
    t = int(np.quantile(total, 0.95))
    return float(pmf[t:].sum()), float(np.mean(total >= t))


def test_la_nula_es_la_del_modelo_literal():
    """Mundo limpio: la actividad varia de dia a dia (~20%) y la Beta-Binomial sigue siendo
    la del modelo (exacta si la actividad fuera pareja)."""
    modelo, literal = _cola(*_nula_y_modelo_literal(estacional=False))
    assert modelo == pytest.approx(literal, abs=0.005)  # ~4,5 errores de Monte Carlo


def test_con_el_cierre_mas_activo_la_nula_no_queda_angosta():
    """Con el cierre al +50% la Beta-Binomial no es exacta y la enmienda no dice que lo sea.
    Dice dos cosas, y son las que se fijan aca: los dias efectivos le dan la varianza del
    modelo (con los dias habiles quedaria ~10% angosta: liberal), y la nula queda centrada
    en R = 1 (H0) aunque en el modelo literal la ventana cargada reciba un poco MENOS que su
    participacion de actividad -- un efecto de segundo orden que solo la vuelve conservadora.
    """
    pmf, total = _nula_y_modelo_literal(estacional=True)
    t = np.arange(pmf.size)
    media = float(np.dot(t, pmf))
    varianza = float(np.dot((t - media) ** 2, pmf))
    # -2% por Monte Carlo; +10% por el primer orden de los dias efectivos (tau / D ~ 6%)
    assert 0.98 <= varianza / float(total.var()) <= 1.10
    assert media >= float(total.mean()) - 0.1  # error estandar de la media simulada ~0,05
    modelo, literal = _cola(pmf, total)
    assert modelo >= literal - 0.005


# -- kappa ----------------------------------------------------------------------------------


def test_estima_la_forma_sembrada_con_actividad_pareja():
    """Con actividad pareja la igualdad de momentos es exacta (el reparto es una Dirichlet)."""
    cal = calendario_habil(meses=1200)
    rng = np.random.default_rng(111)
    documentos = rng.poisson(rng.gamma(0.25, 4.0, size=cal.dias.size))
    ajustes, actividad = _tabla(cal.dias, documentos)
    assert contrastar_campbell_dispersion(ajustes, actividad).dispersion.kappa == pytest.approx(0.25, rel=0.10)


def test_estima_la_forma_sembrada_por_el_generador():
    actividad, ajustes, _ = generar_campbell(ParametrosCampbell(dispersion_dia=1.0), calendario_habil(meses=240), 112)
    assert 0.75 < contrastar_campbell_dispersion(ajustes, actividad).dispersion.kappa < 1.25


def test_sin_efecto_diario_no_inventa_dispersion():
    actividad, ajustes, _ = generar_campbell(ParametrosCampbell(), calendario_habil(meses=240), 113)
    assert contrastar_campbell_dispersion(ajustes, actividad).dispersion.kappa > 10


def test_la_dispersion_se_estima_sin_mirar_la_ventana():
    actividad, ajustes, _ = generar_campbell(ParametrosCampbell(dispersion_dia=2.0), CAL, 121)
    antes = contrastar_campbell_dispersion(ajustes, actividad)
    cierre = np.repeat(CAL.dias[CIERRE], 5)
    extra = pd.DataFrame(
        {
            "fecha_contable": np.datetime_as_string(cierre, unit="D"),
            "cantidad": 1.0,
            "valor": 1.0,
            "documento": [f"EXTRA-{i}" for i in range(cierre.size)],
        }
    )
    despues = contrastar_campbell_dispersion(pd.concat([ajustes, extra], ignore_index=True), actividad)
    assert despues.dispersion == antes.dispersion
    assert despues.contraste.p_valor < 1e-6


def test_sin_dos_documentos_fuera_de_la_ventana_no_se_estima_y_queda_v1():
    primero = np.r_[True, CAL.periodos()[1:] != CAL.periodos()[:-1]]
    ajustes, actividad = _tabla(CAL.dias, np.where(CIERRE, 2, primero.astype(int)))
    firma = contrastar_campbell_dispersion(ajustes, actividad)
    assert not firma.dispersion.estimable and firma.dispersion.kappa == math.inf
    assert firma.contraste == firma.pre_registrado.normalizado


def test_todo_amontonado_en_un_dia_acota_kappa_y_el_p_valor_sigue_valido():
    primero = np.r_[True, CAL.periodos()[1:] != CAL.periodos()[:-1]]
    ajustes, actividad = _tabla(CAL.dias, np.where(primero, 20, np.where(CIERRE, 2, 0)))
    firma = contrastar_campbell_dispersion(ajustes, actividad)
    assert firma.dispersion.kappa == KAPPA_MINIMA
    assert 0.0 <= firma.contraste.p_valor <= 1.0
    assert 0.0 <= firma.contraste.tamano <= 0.05


# -- lectura y comportamiento en mundos fijos ---------------------------------------------------


def test_el_archivo_sucio_se_lee_igual():
    actividad, ajustes, _ = generar_campbell(ParametrosCampbell(concentracion=1.5, dispersion_dia=1.0), CAL, 131)
    limpio = contrastar_campbell_dispersion(ajustes, actividad)
    sucio = contrastar_campbell_dispersion(
        ensuciar(ajustes, semilla=3, **SUCIEDAD["ajustes"]),
        ensuciar(actividad, semilla=4, **SUCIEDAD["actividad"]),
    )
    assert sucio.contraste == limpio.contraste
    assert sucio.dispersion == limpio.dispersion
    assert sucio.pre_registrado.lectura_ajustes.duplicadas > 0


def test_no_dispara_de_mas_con_ajustes_muy_agrupados():
    disparos = [s for s in range(140, 220) if _firma(ParametrosCampbell(dispersion_dia=0.25), s).contraste.dispara]
    assert len(disparos) <= TECHO_DE_DISPAROS_AGRUPADOS, disparos


def test_ve_la_firma_sembrada_con_ajustes_agrupados():
    assert _firma(ParametrosCampbell(concentracion=3.0, dispersion_dia=2.0), 250).contraste.p_valor < 1e-6
    potencia = np.mean(
        [
            _firma(ParametrosCampbell(concentracion=2.0, dispersion_dia=1.0), s).contraste.dispara
            for s in range(260, 280)
        ]
    )
    assert potencia >= 0.9
