"""La demo del ejemplo de la v1 (``examples/run_semaforo_a_asesor.py``) corre offline, de punta a
punta, y cada cifra sale de una funcion de Kern a partir de parametros explicitos.

El ejemplo (tesis de sincronizacion v1, §3): Marketing quiere lanzar en cuatro semanas una campana
de 5.000 u; hoy se pueden comprometer 2.000 y otras 2.000 llegan en tres semanas. Para las 1.000
que faltan hay tres caminos: flete aereo, dos olas o no hacer nada. Las cifras de la v1 son
ilustrativas: la demo no las copia, las calcula -- y por eso cambian cuando cambia un parametro.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _demo():
    spec = importlib.util.spec_from_file_location(
        "run_semaforo_a_asesor", ROOT / "examples" / "run_semaforo_a_asesor.py"
    )
    module = importlib.util.module_from_spec(spec)
    # Registrado antes de ejecutarlo: ``dataclass`` busca el modulo en ``sys.modules`` para resolver
    # las anotaciones en texto (``from __future__ import annotations``).
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _correr(**cambios) -> dict:
    demo = _demo()
    return demo.run(demo.Parametros(**cambios), out=lambda *_: None)


def test_demo_corre_offline_y_muestra_los_cinco_pasos(capsys):
    code = _demo().main([])

    out = capsys.readouterr().out
    assert code == 0
    for paso in ("1. Semaforo", "2. Cuando", "3. A que costo", "4. Quien paga", "5. Borrador"):
        assert paso in out
    out.encode("ascii")  # consola cp1252: solo ASCII


def test_cifras_por_omision():
    """Con las cifras que eligio Marcos (contribucion 40 %, pauta 12 %, prima USD 30/u, 4 semanas)."""
    r = _correr()

    assert r["comprometible_hoy"] == 2000
    assert r["posicion_al_lanzamiento"] == 4000
    assert r["veredicto"] == "red"
    assert r["faltante"] == 1000
    assert r["acelerar_lp"] == 1000
    assert r["precio_sombra"] == pytest.approx(30.0)
    assert r["margen_antes"] == pytest.approx(0.28)
    assert r["margen_despues_aereo"] == pytest.approx(0.22)
    assert r["caminos"]["aereo"]["contribucion"] == pytest.approx(110_000)
    assert r["caminos"]["dos_olas"]["vendidas"] == 5000
    assert r["caminos"]["nada"]["vendidas"] == 4000
    assert r["caminos"]["nada"]["contribucion"] == pytest.approx(100_000)
    assert r["recomendado"] == "dos_olas"
    assert r["ledger_balanceado"] is True


def test_las_cifras_salen_de_los_parametros():
    """Sin prima, el aereo no baja el margen: el 22 % no esta escrito en ningun lado."""
    r = _correr(prima_aereo=0.0)

    assert r["margen_despues_aereo"] == pytest.approx(r["margen_antes"])


def test_si_la_prima_supera_la_contribucion_no_se_vuela():
    """Prima USD 50/u contra USD 40 de contribucion: el programa lineal prefiere perder la venta."""
    r = _correr(prima_aereo=50.0)

    assert r["acelerar_lp"] == 0
    assert r["orden"].index("nada") < r["orden"].index("aereo")


def test_segunda_ola_fuera_de_la_campana_no_vende():
    """Campana de 2 semanas: la 2.a ola llega el dia 15, con la campana cerrada; no es venta de campana."""
    r = _correr(dias_campana=14)

    assert r["caminos"]["dos_olas"]["vendidas"] == 4000
    assert r["caminos"]["dos_olas"]["sobrante"] == 1000


def test_a_igual_contribucion_gana_lo_que_menos_compromete():
    """Con la 2.a ola fuera de la campana y el aereo a perdida, dos olas y nada empatan: gana nada."""
    r = _correr(dias_campana=14, prima_aereo=50.0)

    assert r["recomendado"] == "nada"
    assert r["borrador"]["accion"] is None  # no hay orden que escribir


def test_sin_faltante_no_hay_caminos():
    r = _correr(en_camino=3000)

    assert r["faltante"] == 0
    assert r["recomendado"] is None


@pytest.mark.parametrize("argv", [
    ["--prima-aereo", "-1"],
    ["--dias-campana", "0"],
    ["--precio", "0"],
    ["--precio", "50"],  # contribucion negativa: con costo variable 60 no hay venta que defender
])
def test_banderas_invalidas_fallan(argv):
    with pytest.raises(SystemExit) as exc:
        _demo().main(argv)

    assert exc.value.code != 0


def test_borrador_sin_firma_no_se_aplica():
    b = _correr()["borrador"]

    assert b["accion"] == "dos_olas"
    assert b["sin_firma"] == "rechazado"
    assert b["con_firma"] == "aplicado"
    assert b["reintento"] == "sin duplicar"
    assert b["firma_vencida"] == "rechazado"
