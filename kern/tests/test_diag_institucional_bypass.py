"""El estimador de la presion de bypass B hace lo que el pre-registro dice, y recupera B
donde el registro lo contiene.

Tres capas de evidencia: (1) la formula del servicio reconstruido a mano, caso por caso;
(2) que sobre un mundo simulado sin pausas y sin desvio la reconstruccion es EXACTA --
mismo multiconjunto de servicios que la fisica --, que es la afirmacion de la que depende
que h_hat no tenga sesgo; (3) que en casos simples B_hat cae sobre B. Ademas, la
degradacion en voz alta (constitucion, principio III) y el hallazgo estructural del
acople independiente: lambda_hat * pe_hat no depende del archivo de recepciones.
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from src.diag_institucional.presion_bypass import (
    CRITICO,
    FUENTE_CONCURRENCIA,
    FUENTE_DOTACION,
    MIN_ESPERAS_PARA_TECHO,
    SUBCRITICO,
    SUPERCRITICO,
    clasificar_regimen,
    concurrencia_maxima,
    estimar_b,
    presion_de_techo,
    reconstruir_servicio,
    regimen_de_b,
)
from src.diag_institucional.registros import (
    calendario_habil,
    leer_excepciones,
    normalizar_id,
    parsear_fechas,
)
from src.simworld.institucional import (
    INDEPENDIENTE,
    SUCIEDAD,
    ParametrosCola,
    dotacion_cola,
    ensuciar,
    registros_cola,
    simular_fisica,
)

CAL = calendario_habil()


def _fisica(b: float, semilla: int, tau: float | None = math.inf, ca2: float = 1.0):
    return simular_fisica(ParametrosCola(b=b, ca2=ca2, tau_en_servicios=tau), CAL, semilla)


# -- la formula, a mano ------------------------------------------------------------------


def test_servicio_reconstruido_caso_por_caso():
    # usuario A: caso 1 abre 0 y cierra 1; caso 2 abre 0,5 (espero) y cierra 2,5
    # usuario B: caso 3 abre 3 y cierra 4 (estaba libre); caso 4 abre 4,5 y cierra 5
    r = reconstruir_servicio(
        np.array([0.0, 0.5, 3.0, 4.5]),
        np.array([1.0, 2.5, 4.0, 5.0]),
        np.array(["A", "A", "B", "B"], dtype=object),
    )
    np.testing.assert_allclose(r.servicio, [1.0, 1.5, 1.0, 0.5])
    np.testing.assert_allclose(r.espera, [0.0, 0.5, 0.0, 0.0])
    np.testing.assert_allclose(r.inicio, [0.0, 1.0, 3.0, 4.5])


def test_los_casos_abiertos_sin_usuario_o_imposibles_no_entran_al_servicio():
    r = reconstruir_servicio(
        np.array([0.0, 1.0, 2.0, 3.0]),
        np.array([1.0, np.nan, 3.0, 2.5]),  # abierto, y uno que cierra antes de abrir
        np.array(["A", "A", None, "A"], dtype=object),
    )
    np.testing.assert_allclose(r.servicio, [1.0])


def test_concurrencia_maxima_no_cuenta_un_relevo_como_solape():
    assert concurrencia_maxima(np.array([0.0, 1.0, 2.0]), np.array([1.0, 2.0, 3.0])) == 1
    assert concurrencia_maxima(np.array([0.0, 0.5, 0.6]), np.array([1.0, 2.0, 0.7])) == 3
    assert concurrencia_maxima(np.array([]), np.array([])) == 0


def test_regimenes_con_los_umbrales_del_libro():
    assert regimen_de_b(0.79) == SUBCRITICO
    assert regimen_de_b(0.80) == CRITICO
    assert regimen_de_b(0.999) == CRITICO
    assert regimen_de_b(1.0) == SUPERCRITICO
    with pytest.raises(ValueError):
        regimen_de_b(float("nan"))


def test_la_presion_contra_el_techo_sube_el_regimen_y_nunca_lo_baja():
    assert clasificar_regimen(0.6, 0.51) == SUPERCRITICO
    assert clasificar_regimen(0.6, 0.49) == SUBCRITICO
    assert clasificar_regimen(1.2, 0.10) == SUPERCRITICO
    assert clasificar_regimen(0.9, None) == CRITICO


def test_presion_de_techo_lee_la_forma_de_las_esperas():
    rng = np.random.default_rng(0)
    decreciente = rng.exponential(1.0, 2000)  # cola estable: se aleja del techo
    contra_el_techo = 1.0 - rng.power(1.0 / 3.0, 2000)  # densidad que sube hacia 1
    assert presion_de_techo(decreciente) < 0.2
    assert presion_de_techo(contra_el_techo) > 0.5
    assert presion_de_techo(np.ones(MIN_ESPERAS_PARA_TECHO - 1)) is None
    assert presion_de_techo(np.zeros(500)) is None  # nadie espero


# -- lectura del registro sucio ---------------------------------------------------------


def test_parsear_fechas_acepta_iso_y_barra_dia_primero():
    s = parsear_fechas(pd.Series(["2025-03-04", "04/03/2025", "2025-03-04 08:15:00", "04/03/2025 08:15", "", None]))
    assert s.iloc[0] == pd.Timestamp("2025-03-04") == s.iloc[1]
    assert s.iloc[2] == pd.Timestamp("2025-03-04 08:15") == s.iloc[3]
    assert s.iloc[4:].isna().all()


def test_parsear_fechas_lee_mes_primero_cuando_la_columna_lo_demuestra():
    s = parsear_fechas(pd.Series(["03/04/2025", "03/25/2025"]))
    assert s.iloc[0] == pd.Timestamp("2025-03-04")


def test_normalizar_id_y_ausencias():
    s = normalizar_id(pd.Series([" res-01", "RES-01", "", "nan", None]))
    assert s.iloc[0] == "RES-01" == s.iloc[1]
    assert s.iloc[2:].isna().all()


def test_el_duplicado_se_descarta_por_clave_y_se_cuenta():
    log = pd.DataFrame(
        {
            "id": ["EXC-1", " exc-1", "EXC-2", None],
            "ts_apertura": ["2025-01-02 08:00:00"] * 4,
            "ts_cierre": ["2025-01-02 09:00:00"] * 4,
            "usuario_resolutor": ["RES-01"] * 4,
            "tipo": ["cantidad"] * 4,
        }
    )
    leido, lectura = leer_excepciones(log)
    assert len(leido) == 2
    assert (lectura.filas, lectura.duplicadas, lectura.invalidas) == (4, 1, 1)


def test_falta_una_columna_del_contrato():
    with pytest.raises(ValueError, match="usuario_resolutor"):
        leer_excepciones(pd.DataFrame({"id": [], "ts_apertura": [], "ts_cierre": [], "tipo": []}))


def test_el_calendario_va_y_vuelve_y_salta_la_noche():
    t = np.array([0.0, 0.25, 3.999, 100.5, 260.75])
    np.testing.assert_allclose(CAL.a_operativo(CAL.a_calendario(t)), t, atol=1e-4)
    # la noche no existe para la cola: el cierre de un turno es el inicio del siguiente
    viernes_cierre = np.array(["2025-01-03T16:00:00"], dtype="datetime64[s]")
    lunes_apertura = np.array(["2025-01-06T08:00:00"], dtype="datetime64[s]")
    assert CAL.a_operativo(viernes_cierre)[0] == CAL.a_operativo(lunes_apertura)[0] == 3.0
    sabado = np.array(["2025-01-04T11:00:00"], dtype="datetime64[s]")
    assert CAL.a_operativo(sabado)[0] == 3.0
    assert np.isnan(CAL.a_operativo(np.array(["NaT"], dtype="datetime64[s]"))[0])


# -- el estimador sobre mundos simulados ------------------------------------------------


def test_sin_pausas_la_reconstruccion_es_exacta():
    f = _fisica(0.9, semilla=1100)
    excepciones, _ = registros_cola(f)
    leido, _ = leer_excepciones(excepciones)
    r = reconstruir_servicio(
        CAL.a_operativo(leido["apertura"].to_numpy("datetime64[s]")),
        CAL.a_operativo(leido["cierre"].to_numpy("datetime64[s]")),
        leido["usuario"].to_numpy(dtype=object),
    )
    cerrada = np.isfinite(f.fin) & (f.fin <= CAL.n_turnos)
    np.testing.assert_allclose(np.sort(r.servicio), np.sort(f.servicio[cerrada]), atol=2e-4)
    np.testing.assert_allclose(np.sort(r.espera), np.sort((f.inicio - f.llegada)[cerrada]), atol=2e-4)


@pytest.mark.parametrize("b", [0.5, 0.7])
def test_recupera_b_en_casos_simples(b):
    f = _fisica(b, semilla=1101)
    e = estimar_b(*registros_cola(f), CAL)
    assert e.b_hat == pytest.approx(b, abs=0.03)
    assert e.lambda_hat == pytest.approx(f.verdad.lam, rel=0.01)
    assert e.pe_hat == pytest.approx(f.verdad.pe, rel=0.04)
    assert e.h_hat == pytest.approx(f.verdad.h, rel=0.04)
    assert (e.n_hat, e.fuente_n) == (2, FUENTE_CONCURRENCIA)
    assert e.regimen == regimen_de_b(b) == SUBCRITICO
    assert e.wq_predicha is not None and e.advertencias == ()


def test_sin_desvio_b_mayor_que_uno_se_ve_directamente():
    f = _fisica(1.25, semilla=1102)
    e = estimar_b(*registros_cola(f), CAL)
    assert e.b_hat == pytest.approx(1.25, abs=0.05)
    assert e.regimen == SUPERCRITICO
    assert e.wq_predicha is None  # la cola de referencia es inestable


def test_con_desvio_el_log_censurado_clava_b_hat_en_la_capacidad_y_la_presion_lo_rescata():
    f = _fisica(1.5, semilla=1103, tau=None)
    e = estimar_b(*registros_cola(f), CAL)
    # B = 1,5, pero lo atendido es la capacidad: B_hat queda en 1 +- los casos abiertos al cierre
    assert e.b_hat == pytest.approx(1.0, abs=0.01)
    assert e.presion_techo > 0.5
    assert e.regimen == SUPERCRITICO


def test_la_dotacion_manda_sobre_la_concurrencia():
    f = _fisica(0.7, semilla=1104)
    roster = dotacion_cola(f).assign(personas_para_excepciones=3)
    e = estimar_b(*registros_cola(f), CAL, dotacion=roster)
    assert (e.n_hat, e.fuente_n) == (3, FUENTE_DOTACION)


def test_el_registro_sucio_se_lee_igual_que_el_limpio():
    f = _fisica(0.95, semilla=1105, tau=None, ca2=2.0)
    excepciones, recepciones = registros_cola(f, subregistro=0.1)
    limpio = estimar_b(excepciones, recepciones, CAL)
    sucio = estimar_b(
        ensuciar(excepciones, semilla=1, **SUCIEDAD["excepciones"]),
        ensuciar(recepciones, semilla=2, **SUCIEDAD["recepciones"]),
        CAL,
    )
    for campo in ("recepciones", "casos", "lambda_hat", "pe_hat", "h_hat", "n_hat", "b_hat", "presion_techo"):
        assert getattr(sucio, campo) == getattr(limpio, campo), campo
    assert sucio.lectura_excepciones.duplicadas > 0 and sucio.lectura_recepciones.duplicadas > 0


def test_con_acople_independiente_el_producto_lambda_pe_no_mira_las_recepciones():
    f = _fisica(0.8, semilla=1106, tau=None)
    completo = estimar_b(*registros_cola(f), CAL)
    parcial = estimar_b(*registros_cola(f, subregistro=0.2, acople=INDEPENDIENTE), CAL)
    assert parcial.lambda_hat < completo.lambda_hat
    assert parcial.pe_hat > completo.pe_hat
    assert parcial.lambda_hat * parcial.pe_hat == pytest.approx(completo.lambda_hat * completo.pe_hat, rel=1e-12)
    assert parcial.b_hat == pytest.approx(completo.b_hat, rel=1e-12)


def test_sin_recepciones_ni_casos_la_degradacion_es_ruidosa():
    f = _fisica(0.7, semilla=1107)
    excepciones, recepciones = registros_cola(f)
    sin_rec = estimar_b(excepciones, recepciones.iloc[0:0], CAL)
    assert sin_rec.lambda_hat is None and sin_rec.b_hat is None and sin_rec.regimen is None
    assert any("recepciones" in a for a in sin_rec.advertencias)
    sin_casos = estimar_b(excepciones.iloc[0:0], recepciones, CAL)
    assert sin_casos.h_hat is None and sin_casos.b_hat is None
    assert sin_casos.presion_techo is None and len(sin_casos.advertencias) >= 2
