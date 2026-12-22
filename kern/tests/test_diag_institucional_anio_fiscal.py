"""Periodos anuales y conteos diarios en la firma de Campbell (enmienda del 2026-11-03).

Lo que se exige: con el periodo mensual nada cambia; un periodo anual cierra el dia que se
le pide; los conteos por dia dan EXACTAMENTE lo mismo que una fila por documento; y la
lectura partida, que se usa con millones de documentos, da la misma cola que la PMF
completa.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.diag_institucional import firma_campbell, firma_campbell_dispersion
from src.diag_institucional.firma_campbell import (
    _cola_superior,
    _lectura_partida,
    _pmfs_binomiales,
    contrastar_campbell,
    contrastar_campbell_conteos,
    distribucion_nula,
    p_valor_exacto,
    periodos_de,
    tamano_exacto,
    ventana_de_cierre,
)
from src.diag_institucional.firma_campbell_dispersion import (
    _pmfs_beta_binomiales,
    contrastar_campbell_dispersion,
    contrastar_campbell_dispersion_conteos,
    distribucion_nula_beta_binomial,
)
from src.diag_institucional.registros import calendario_habil
from src.simworld.institucional import ParametrosCampbell, generar_campbell

CAL = calendario_habil()
ANIO_FISCAL_EEUU = (9, 30)


def _dias(*fechas: str) -> np.ndarray:
    return np.array(fechas, dtype="datetime64[D]")


def _conteos(ajustes: pd.DataFrame) -> pd.DataFrame:
    por_dia = ajustes["fecha_contable"].value_counts().sort_index()
    return pd.DataFrame({"fecha": por_dia.index, "documentos": por_dia.to_numpy()})


def test_con_el_mes_nada_cambia():
    np.testing.assert_array_equal(periodos_de(CAL.dias), CAL.dias.astype("datetime64[M]"))
    np.testing.assert_array_equal(ventana_de_cierre(CAL.dias, 3), ventana_de_cierre(CAL.dias, 3, "mes"))


def test_el_anio_fiscal_de_eeuu_cierra_el_30_de_septiembre():
    np.testing.assert_array_equal(
        periodos_de(_dias("2008-09-30", "2008-10-01", "2009-02-28"), ANIO_FISCAL_EEUU),
        _dias("2008-09-30", "2009-09-30", "2009-09-30"),
    )
    np.testing.assert_array_equal(
        periodos_de(_dias("2008-06-15", "2008-06-16"), (6, 15)), _dias("2008-06-15", "2009-06-15")
    )
    with pytest.raises(ValueError):
        periodos_de(CAL.dias, "trimestre")


def test_la_ventana_anual_son_los_ultimos_k_dias_habiles_de_cada_anio():
    todos = np.arange(np.datetime64("2007-10-01"), np.datetime64("2009-10-01"), dtype="datetime64[D]")
    habiles = todos[np.is_busday(todos)]
    marca = ventana_de_cierre(habiles, 5, ANIO_FISCAL_EEUU)
    assert marca.sum() == 10
    assert list(habiles[marca][:5]) == list(_dias("2008-09-24", "2008-09-25", "2008-09-26", "2008-09-29", "2008-09-30"))


@pytest.mark.parametrize("periodo", ["mes", ANIO_FISCAL_EEUU])
def test_los_conteos_dan_lo_mismo_que_una_fila_por_documento(periodo):
    actividad, ajustes, _ = generar_campbell(ParametrosCampbell(concentracion=1.5), CAL, 3)
    filas = contrastar_campbell(ajustes, actividad, periodo=periodo)
    conteos = contrastar_campbell_conteos(_conteos(ajustes), actividad, periodo=periodo)
    assert conteos.periodos == filas.periodos
    assert conteos.normalizado == filas.normalizado
    assert conteos.sin_normalizar == filas.sin_normalizar
    assert conteos.ajustes_fuera_de_calendario == filas.ajustes_fuera_de_calendario

    v2_filas = contrastar_campbell_dispersion(ajustes, actividad, periodo=periodo)
    v2_conteos = contrastar_campbell_dispersion_conteos(_conteos(ajustes), actividad, periodo=periodo)
    assert v2_conteos.dispersion == v2_filas.dispersion
    assert v2_conteos.contraste == v2_filas.contraste


def test_conteos_mal_formados_fallan():
    actividad, ajustes, _ = generar_campbell(ParametrosCampbell(), CAL, 4)
    buenos = _conteos(ajustes)
    with pytest.raises(ValueError):
        contrastar_campbell_conteos(pd.concat([buenos, buenos.head(1)]), actividad)
    with pytest.raises(ValueError):
        contrastar_campbell_conteos(buenos.assign(documentos=-1), actividad)
    with pytest.raises(ValueError):
        contrastar_campbell_conteos(buenos.rename(columns={"documentos": "n"}), actividad)


@pytest.mark.parametrize("ensayos", [[40, 25], [30, 0, 22], [12, 18, 9, 30]])
def test_la_lectura_partida_es_la_cola_exacta(ensayos):
    ensayos = np.array(ensayos)
    probs = np.linspace(0.1, 0.3, ensayos.size)
    cola = _cola_superior(distribucion_nula(ensayos, probs))
    for t in (0, 3, 10, 20, int(ensayos.sum()), int(ensayos.sum()) + 1):
        p, tamano = _lectura_partida(_pmfs_binomiales(ensayos, probs), t, 0.05)
        assert p == pytest.approx(p_valor_exacto(ensayos, probs, t), rel=1e-12, abs=1e-15)
        assert tamano == pytest.approx(tamano_exacto(ensayos, probs, 0.05), rel=1e-12, abs=1e-15)
    assert cola[0] == pytest.approx(1.0)

    dias = np.full(ensayos.size, 21.0)
    pmf_bb = distribucion_nula_beta_binomial(ensayos, probs, dias, 0.7)
    cola_bb = _cola_superior(pmf_bb)
    for t in (1, 8, 15):
        p, _ = _lectura_partida(_pmfs_beta_binomiales(ensayos, probs, dias, 0.7), t, 0.05)
        assert p == pytest.approx(float(cola_bb[t]), rel=1e-12, abs=1e-15)


def test_con_muchos_documentos_la_lectura_partida_decide_igual(monkeypatch):
    actividad, ajustes, _ = generar_campbell(ParametrosCampbell(concentracion=2.0), CAL, 5)
    directa_v1 = contrastar_campbell(ajustes, actividad)
    directa_v2 = contrastar_campbell_dispersion(ajustes, actividad)
    monkeypatch.setattr(firma_campbell, "MAX_CONVOLUCION_DIRECTA", 0)
    monkeypatch.setattr(firma_campbell_dispersion, "MAX_CONVOLUCION_DIRECTA", 0)
    partida_v1 = contrastar_campbell(ajustes, actividad)
    partida_v2 = contrastar_campbell_dispersion(ajustes, actividad)
    for directa, partida in ((directa_v1.normalizado, partida_v1.normalizado), (directa_v2.contraste, partida_v2.contraste)):
        assert partida.p_valor == pytest.approx(directa.p_valor, rel=1e-10, abs=1e-14)
        assert partida.tamano == pytest.approx(directa.tamano, rel=1e-10, abs=1e-14)
        assert partida.dispara == directa.dispara
