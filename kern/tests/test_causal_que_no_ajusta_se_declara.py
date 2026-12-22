"""Un ajuste causal que no se pudo correr no puede salir vestido de univariado.

El defecto, medido antes de arreglarlo: ``jobs/forecast_job.py::_sku_forecast``
envolvia el ajuste causal (#394) en ``except Exception: pass``. Con una covariable
desalineada -- 10 valores de promocion para 12 periodos de demanda --
``fit_causal_forecast`` levanta ``ValueError`` y el SKU salia con el pronostico
univariado: 10,0 unidades contra las 35,0 del causal sobre la misma serie, con
``causal_accepted=False`` y ``delta_aic=None``. Ni el ``SkuForecast``, ni el
resumen, ni el deck, ni el CSV lo decian, y ``causal_accepted=False`` se lee como
"el gate de AIC lo rechazo" cuando el gate nunca corrio.

Un rechazo del gate es una MEDICION (``delta_aic`` dice por cuanto). Una falla no
midio nada. Estos tests fijan esa diferencia y las dos direcciones del arreglo: la
falla de DATOS se declara en todas las superficies, y un error que no es de datos
levanta en vez de esconderse detras del univariado.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from jobs import forecast_job as fj

_PROMO = [0.0, 1.0, 0.0, 0.0, 1.0, 0.0, 0.0, 1.0, 0.0, 0.0, 1.0, 0.0]
#: Sin ruido: la promocion explica la serie entera, asi que el causal se adopta
#: (35,0 con promocion el periodo que viene) y el univariado dice 10,0.
_DEMANDA = [10.0 + 25.0 * p for p in _PROMO]
_DESALINEADA = "covariate 'promo' has length 10, expected 12"
_HALLAZGO_DE_FALLA = "Causal forecast not evaluated"


def _corrida(covariable: list[float] | None = None, **kwargs) -> fj.ForecastJobReport:
    if covariable is None:
        return fj.run({"SKU-A": list(_DEMANDA)}, **kwargs)
    return fj.run(
        {"SKU-A": list(_DEMANDA)},
        covariates_by_sku={"SKU-A": {"promo": covariable}},
        future_covariates_by_sku={"SKU-A": {"promo": 1.0}},
        **kwargs,
    )


def test_una_covariable_desalineada_se_declara_en_el_sku():
    univariado = _corrida().skus[0]
    sku = _corrida(_PROMO[:10]).skus[0]

    # El respaldo sigue siendo el univariado: lo que cambia es que se DICE.
    assert sku.method == univariado.method
    assert sku.forecast == univariado.forecast
    assert sku.causal_accepted is False
    # El gate nunca corrio: no hay delta que reportar, y un 0.0 inventaria uno.
    assert sku.delta_aic is None
    assert sku.causal_result is None
    assert sku.causal_failure == _DESALINEADA


def test_el_resumen_nombra_el_sku_que_cayo_al_univariado():
    report = _corrida(_PROMO[:10])

    assert "SKU-A" in report.summary
    assert "univariate" in report.summary


def test_el_deck_tiene_un_hallazgo_con_el_sku_y_el_motivo():
    deck = fj.build_deck(_corrida(_PROMO[:10]))

    hallazgos = [f for f in deck.findings if f.title.startswith(_HALLAZGO_DE_FALLA)]
    assert len(hallazgos) == 1, [f.title for f in deck.findings]
    assert f"SKU-A: {_DESALINEADA}" in hallazgos[0].detail


def test_el_registro_csv_lleva_el_motivo(tmp_path):
    rutas = fj.write_operational(_corrida(_PROMO[:10]), tmp_path)

    fila = pd.read_csv(rutas["csv"]).iloc[0]
    assert fila["causal_failure"] == _DESALINEADA


def test_una_serie_corta_con_covariables_tambien_se_declara():
    """Cinco periodos con columna de promocion. El job se salteaba el ajuste con su
    propia copia de la regla de seis periodos, y tambien en silencio: ahora la regla
    vive solo en el motor y su negativa viaja como cualquier otra falla de datos."""
    df = pd.DataFrame({
        "sku": ["CORTO"] * 5,
        "period": range(5),
        "demand": [10.0, 35.0, 10.0, 10.0, 35.0],
        "promo": [0, 1, 0, 0, 1],
    })

    report = fj.run(fj.prepare_records(df, {"future_covariates": {"promo": 1.0}}))
    sku = report.skus[0]

    assert sku.causal_result is None
    assert sku.delta_aic is None
    assert sku.causal_failure == "at least 6 demand periods are required, got 5"
    assert "CORTO" in report.summary


class _DefectoDelMotor(Exception):
    """Un error que no sale de los datos del cliente sino del codigo."""


def test_un_error_que_no_es_de_datos_levanta(monkeypatch):
    def _falla(*_args, **_kwargs):
        raise _DefectoDelMotor("defecto en el motor, no en el archivo")

    monkeypatch.setattr(fj, "fit_causal_forecast", _falla)

    with pytest.raises(_DefectoDelMotor):
        _corrida(_PROMO)


@pytest.mark.parametrize(
    ("error", "motivo"),
    [
        # Sin mensaje: "" quiere decir "no hubo falla", asi que el motivo cae al tipo.
        (ValueError(), "ValueError"),
        # Falla numerica sobre los datos: numpy deriva LinAlgError de ValueError.
        (np.linalg.LinAlgError("SVD did not converge"), "SVD did not converge"),
    ],
)
def test_toda_falla_de_datos_se_declara_con_un_motivo(monkeypatch, error, motivo):
    def _falla(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(fj, "fit_causal_forecast", _falla)

    assert _corrida(_PROMO).skus[0].causal_failure == motivo


def test_el_deck_imprime_la_tolerancia_que_uso_run_y_no_un_literal():
    report = _corrida(_PROMO, aic_tolerance=3.5)
    assert report.skus[0].causal_accepted is True

    causal = next(
        f for f in fj.build_deck(report).findings if f.title.startswith("Causal Multivariate")
    )
    assert "ΔAIC <= -3.5" in causal.detail
    assert "-2.0" not in causal.detail
    # El mismo gate, escrito igual en las dos superficies que lo nombran.
    assert "ΔAIC <= -3.5" in report.summary
    # Y un causal que ajusta no tiene ninguna falla que declarar.
    assert report.skus[0].causal_failure == ""


def test_un_rechazo_del_gate_es_una_medicion_y_no_una_falla():
    """Covariable de ruido: el gate corre y la rechaza. Eso SI midio algo."""
    rng = np.random.default_rng(99)
    demanda = (50.0 + rng.normal(0.0, 1.0, 12)).tolist()
    ruido = rng.uniform(0.0, 1.0, 12).tolist()

    report = fj.run(
        {"RUIDO": demanda},
        covariates_by_sku={"RUIDO": {"promo": ruido}},
        future_covariates_by_sku={"RUIDO": {"promo": 0.5}},
    )
    sku = report.skus[0]

    assert sku.causal_accepted is False
    assert sku.delta_aic is not None
    assert sku.causal_failure == ""
    assert not any(
        f.title.startswith(_HALLAZGO_DE_FALLA) for f in fj.build_deck(report).findings
    )


def test_sin_covariables_no_hay_nada_que_declarar():
    report = _corrida()

    assert report.skus[0].causal_failure == ""
    assert "causal" not in report.summary.lower()
    assert not any(
        f.title.startswith(_HALLAZGO_DE_FALLA) for f in fj.build_deck(report).findings
    )
