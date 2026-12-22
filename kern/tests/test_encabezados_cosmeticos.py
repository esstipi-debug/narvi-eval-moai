"""La cosmetica de un encabezado no vuelve inaceptable un archivo valido.

Plan ``specs/003-frontera-determinista/plan.md`` (PR-1a, invariante I4). Medido el
2026-11-13 sobre el fixture valido de cada herramienta (el que ya usa
``examples/run_capability_smoke.py``): con los encabezados en MAYUSCULAS lo aceptaban 3;
con espacios alrededor, 1. El mismo archivo pasaba por ``jobs/intake.py`` (que normaliza) y
moria en el job que el cliente ve, porque 36 copias de "elegir columna" comparaban exacto.

El arnes: el fixture tal cual tiene que preparar ``ok`` (control: si no, el caso no mide
nada y se declara), y despues cada variante cosmetica tiene que preparar ``ok`` tambien.
"""

from __future__ import annotations

import pytest

from examples import run_capability_smoke as smoke
from nosilo_core import llm
from nosilo_core.types import JobRequest
from scm_agent.tools import build_default_registry

#: Herramientas con fixture CSV que NO entran a la medicion, con la razon.
FUERA_DE_LA_MEDICION: dict[str, str] = {
    "launch_readiness": (
        "necesita un segundo archivo (params['inventory_path']) que el arnes de humo arma "
        "aparte: su fixture solo no prepara, asi que no mide la cosmetica de nada"
    ),
}


def _variante(csv: str, como) -> str:
    lineas = csv.splitlines()
    encabezados = lineas[0].split(",")
    return "\n".join([",".join(como(h) for h in encabezados), *lineas[1:]]) + "\n"


VARIANTES = {
    "mayusculas": lambda h: h.upper(),
    "espacios": lambda h: f" {h} ",
}


@pytest.fixture(scope="module")
def registro():
    return build_default_registry()


def _prepara(registro, clave: str, csv: str, carpeta, como=None) -> str:
    """``como``: la misma cosmetica aplicada a todo override que nombra una columna del
    archivo. Un mapeo explicito se compara EXACTO (``src/columns.py``, regla 1), asi que un
    operador cuyo archivo dice ``ORDER_STATUS`` lo nombra asi."""
    ruta = carpeta / f"{clave}.csv"
    ruta.write_text(csv, encoding="utf-8")
    encabezados = set(smoke._CSV[clave].splitlines()[0].split(","))
    params = {
        k: (como(v) if como is not None and isinstance(v, str) and v in encabezados else v)
        for k, v in (smoke._OVERRIDES.get(clave) or {}).items()
    }
    pedido = JobRequest(brief=smoke._BRIEF.get(clave, f"run {clave}"), data_path=str(ruta), params=params)
    return registro.get(clave).prepare(pedido, llm.RulesFallback())


CLAVES = sorted(k for k in smoke._CSV if k not in FUERA_DE_LA_MEDICION)


@pytest.mark.parametrize("clave", CLAVES)
def test_el_fixture_tal_cual_prepara(clave, registro, tmp_path):
    """Control positivo: un caso que ya falla sin cosmetica no mide la cosmetica."""
    assert _prepara(registro, clave, smoke._CSV[clave], tmp_path).status == "ok"


@pytest.mark.parametrize("variante", sorted(VARIANTES))
@pytest.mark.parametrize("clave", CLAVES)
def test_la_cosmetica_no_vuelve_inaceptable_el_archivo(clave, variante, registro, tmp_path):
    csv = _variante(smoke._CSV[clave], VARIANTES[variante])

    assert _prepara(registro, clave, csv, tmp_path, VARIANTES[variante]).status == "ok"


@pytest.mark.parametrize("clave", CLAVES)
def test_un_csv_con_punto_y_coma_se_rechaza_nombrando_el_separador(clave, registro, tmp_path):
    """Se rechaza A PROPOSITO (plan 003, PR-1b): ese archivo suele traer coma decimal y punto
    de miles, y leerlo sin entender ese formato da numeros mil veces mal. Lo que cambia es
    que el rechazo dice por que, en vez de "no encuentro las columnas"."""
    csv = smoke._CSV[clave].replace(",", ";")

    preparado = _prepara(registro, clave, csv, tmp_path)

    assert preparado.status == "needs_data"
    assert "semicolon" in " ".join(preparado.messages).lower(), preparado.messages
