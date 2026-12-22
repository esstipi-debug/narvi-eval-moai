"""La regla que el gemelo escribe como formula de Excel da el numero del motor.

La maquina de desarrollo no tiene Excel, asi que estas formulas no se evaluan
con Excel. Esta prueba hace la otra mitad: sigue las referencias que el gemelo
escribio (stock, transito y senal) hasta la hoja original, aplica la regla que
dice la formula y exige el numero del motor en CADA linea de cada muestra.

Se pone roja si una referencia apunta a otra columna o a otra fila, si la
formula cambia de forma, o si la regla escrita deja de ser la que corre ``run()``.
"""

from __future__ import annotations

import math
import re

import pytest
from openpyxl import load_workbook

from jobs import excel_replenishment_job as job
from src import excel_twin as twin
from src import planilla_mirror as pm
from webapp import cockpit_samples as samples

_REFERENCE = re.compile(r"^='(?P<sheet>(?:[^']|'')+)'!(?P<cell>[A-Z]+[0-9]+)$")


def _referenced(wb, formula: str | None) -> float:
    """El numero de la celda a la que apunta ``='Hoja'!C5``. Vacio cuenta 0, como ``N()`` en Excel."""
    if formula is None:
        return 0.0
    match = _REFERENCE.match(formula)
    assert match, f"no es una referencia a la hoja original: {formula!r}"
    value = wb[match["sheet"].replace("''", "'")][match["cell"]].value
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _excel_round(value: float, digits: int) -> float:
    """``ROUND`` de Excel: la mitad se aleja del cero (Python redondea al par)."""
    scale = 10**digits
    return math.copysign(math.floor(abs(value) * scale + 0.5) / scale, value)


def _gemelo(sample_id, tmp_path):
    src = samples.build_sample(sample_id, tmp_path)
    payload = job.prepare(str(src), {})
    report = job.run(payload)
    result = twin.build_twin(src, tmp_path / twin.twin_name(src.name), payload=payload, report=report,
                             mirror=pm.build_mirror(src, payload))
    return payload, report, load_workbook(result.path)


@pytest.mark.parametrize("sample_id", ["repuestos", "trampas", "cobertura"])
def test_la_regla_escrita_da_el_numero_del_motor_en_cada_linea(sample_id, tmp_path):
    _payload, report, wb = _gemelo(sample_id, tmp_path)
    hoja, mapa = wb["Narvi_Propuesta"], wb["Narvi_Mapa"]
    cobertura, factor = mapa["B4"].value, mapa["B5"].value

    for fila in range(2, hoja.max_row + 1):
        senal = _referenced(wb, hoja[f"F{fila}"].value)
        posicion = _referenced(wb, hoja[f"D{fila}"].value) + _referenced(wb, hoja[f"E{fila}"].value)
        if report.mode == "demand-cover":
            assert hoja[f"L{fila}"].value == f"=MAX(0,ROUND(F{fila}*Narvi_Mapa!$B$4-(D{fila}+N(E{fila})),1))"
            recalculo = max(0.0, _excel_round(senal * cobertura - posicion, 1))
        else:
            assert hoja[f"L{fila}"].value.startswith(f"=IF((D{fila}+N(E{fila}))<F{fila},")
            recalculo = max(0.0, _excel_round(senal * factor - posicion, 1)) if posicion < senal else 0.0

        assert recalculo == pytest.approx(hoja[f"I{fila}"].value, abs=0.1), hoja[f"A{fila}"].value


@pytest.mark.parametrize("sample_id", ["repuestos", "trampas", "cobertura"])
def test_el_valor_de_cada_linea_sale_del_costo_de_la_hoja_original(sample_id, tmp_path):
    payload, report, wb = _gemelo(sample_id, tmp_path)
    hoja = wb["Narvi_Propuesta"]
    costo = {row.sku: row.cost for row in payload["rows"]}
    total = 0.0

    for fila in range(2, hoja.max_row + 1):
        assert hoja[f"O{fila}"].value == f"=J{fila}*N(N{fila})"
        total += hoja[f"J{fila}"].value * _referenced(wb, hoja[f"N{fila}"].value)

    assert total == pytest.approx(sum(ln.restock_qty * costo[ln.sku] for ln in report.lines))


def test_la_lectura_de_una_referencia_escapa_las_comillas_del_nombre_de_hoja():
    assert _REFERENCE.match("='Stock d''Or'!C5")["sheet"] == "Stock d''Or"
