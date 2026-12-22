"""Lo que el diagnostico aprueba, la herramienta lo acepta.

Plan ``specs/003-frontera-determinista/plan.md`` (PR-1a, invariante I5). El diagnostico de
una carpeta del cliente (``jobs/intake_scan_job.py`` -> ``src/intake_scan.py``) lee los
encabezados con el vocabulario y la normalizacion de ``jobs/intake.py`` y dice, por
herramienta, verde / amarillo / rojo. La herramienta, despues, los leia con su propia lista
exacta. Un "verde" del diagnostico sobre un archivo que la herramienta rechaza es la falla
que el diagnostico existe para evitar: el cliente sube, le dicen que esta todo, corre, y
recibe ``needs_data``.

Dos mediciones sobre el fixture valido de cada herramienta que declara sus columnas
(el de ``examples/run_capability_smoke.py``):

- **cosmetica** (mayusculas, espacios, ``Title Case``, guiones): medido el 2026-11-14 sobre
  el arbol de antes de ``src/columns.py``, el diagnostico aprobaba 80 variantes y la
  herramienta rechazaba 64. Despues: 0, y asi tiene que quedar.
- **alias** (cada palabra del vocabulario de ``intake`` en lugar del encabezado original):
  413 aprobadas; la herramienta rechazaba 306 antes y 287 despues. Llevar el vocabulario de
  ``intake`` a cada herramienta cambia que columna gana en cruces como ``price`` ->
  ``unit_cost`` y es un trabajo aparte; aca el numero queda CONGELADO: no sube.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from examples import run_capability_smoke as smoke
from jobs import intake, intake_scan_job
from nosilo_core import llm
from nosilo_core.types import JobRequest
from scm_agent.tools import build_default_registry
from src.intake_scan import GREEN, YELLOW

#: El techo de falsos verdes por alias, medido tras la desambiguacion fail-closed de precios/costos. Solo baja.
TECHO_FALSOS_VERDES_POR_ALIAS = 341

#: Fuera de la medicion, con la razon (como en tests/test_encabezados_cosmeticos.py).
FUERA_DE_LA_MEDICION = {
    "launch_readiness": "necesita un segundo archivo (params['inventory_path']); su fixture solo no prepara",
}

COSMETICAS = {
    "mayusculas": str.upper,
    "espacios": lambda h: f" {h} ",
    "titulo": lambda h: h.replace("_", " ").title(),
    "guiones": lambda h: h.replace("_", "-"),
}


@pytest.fixture(scope="module")
def registro():
    return build_default_registry()


def _claves(registro) -> list[str]:
    return [
        k for k in sorted(smoke._CSV)
        if registro.get(k).required_columns and k not in FUERA_DE_LA_MEDICION
    ]


def _variante(csv: str, como, solo: str | None = None) -> str:
    lineas = csv.splitlines()
    encabezados = [como(h) if solo in (None, h) else h for h in lineas[0].split(",")]
    return "\n".join([",".join(encabezados), *lineas[1:]]) + "\n"


def _veredictos(registro, clave: str, csv: str, carpeta: Path) -> tuple[str, str]:
    """(lo que dice el diagnostico para ``clave``, lo que contesta su ``prepare``)."""
    carpeta.mkdir()
    archivo = carpeta / "datos.csv"
    archivo.write_text(csv, encoding="utf-8")
    reporte = intake_scan_job.run(intake_scan_job.prepare(str(carpeta), {}), {})
    diagnostico = next(v.state for v in reporte.verdicts if v.tool_key == clave)
    pedido = JobRequest(brief="x", data_path=str(archivo), params=dict(smoke._OVERRIDES.get(clave) or {}))
    return diagnostico, registro.get(clave).prepare(pedido, llm.RulesFallback()).status


def _falsos_verdes(registro, casos, carpeta: Path) -> tuple[int, list[str]]:
    aprobados, falsos = 0, []
    for n, (clave, nombre, csv) in enumerate(casos):
        diagnostico, preparado = _veredictos(registro, clave, csv, carpeta / str(n))
        if diagnostico in (GREEN, YELLOW):
            aprobados += 1
            if preparado != "ok":
                falsos.append(f"{clave}/{nombre}: {preparado}")
    return aprobados, falsos


def test_la_cosmetica_que_el_diagnostico_aprueba_la_herramienta_la_acepta(registro, tmp_path):
    casos = [
        (clave, nombre, _variante(smoke._CSV[clave], como))
        for clave in _claves(registro) for nombre, como in COSMETICAS.items()
    ]

    aprobados, falsos = _falsos_verdes(registro, casos, tmp_path)

    assert aprobados >= 60, f"control: el diagnostico tiene que aprobar la mayoria ({aprobados})"
    assert not falsos, f"verde en el diagnostico y rechazo en la herramienta: {falsos}"


def test_los_falsos_verdes_por_alias_no_suben(registro, tmp_path):
    casos = []
    for clave in _claves(registro):
        base = smoke._CSV[clave]
        herramienta = registro.get(clave)
        canonicas = tuple(c for c in herramienta.required_columns if c in intake.ALIASES)
        if not canonicas:
            continue
        columnas = pd.DataFrame(columns=base.splitlines()[0].split(","))
        mapa = intake.detect_columns(columnas, required=(), optional=canonicas).mapping
        for canonica, original in mapa.items():
            for palabra in intake.ALIASES[canonica]:
                if palabra != original:
                    casos.append((clave, f"{canonica}={palabra}", _variante(base, lambda h, p=palabra: p, original)))

    aprobados, falsos = _falsos_verdes(registro, casos, tmp_path)

    assert aprobados >= 400, f"control: la grilla de alias se encogio ({aprobados} aprobados)"
    assert len(falsos) <= TECHO_FALSOS_VERDES_POR_ALIAS, (
        f"{len(falsos)} falsos verdes por alias, techo {TECHO_FALSOS_VERDES_POR_ALIAS}: "
        "un cambio hizo que el diagnostico apruebe mas archivos que las herramientas rechazan"
    )
    if len(falsos) < TECHO_FALSOS_VERDES_POR_ALIAS:
        pytest.fail(
            f"bajo a {len(falsos)}: baja TECHO_FALSOS_VERDES_POR_ALIAS en el mismo cambio, "
            "asi el techo sigue siendo el piso real"
        )
