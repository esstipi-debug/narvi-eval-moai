"""La fila TOTAL de una planilla no es un SKU (``jobs/excel_replenishment_job.py``).

``src/excel_hygiene.py`` ya la descartaba en el camino de ``jobs/intake.py``. La
reposicion lee la planilla por su cuenta y la dejaba entrar como un producto mas:
con casi todo bajo su punto de reorden, la suma del stock queda bajo la suma de
los puntos de reorden y el plan pedia unidades para un "SKU TOTAL", con su celda
lista para escribirse en la planilla del cliente.
"""

from __future__ import annotations

from openpyxl import Workbook

from jobs import excel_replenishment_job as job

SHEET = "Stock"
#: Casi todo bajo el punto de reorden: stock total 223 contra 510 de reorden.
FILAS = (
    ("00412", "Motor bobina", 45, 120, 95.0),
    ("00122", "Correa", 68, 90, 18.0),
    ("01004", "Rodamiento", 110, 300, 8.2),
)


def _planilla(path, filas=FILAS, *, cierre: str | None = "TOTAL"):
    wb = Workbook()
    ws = wb.active
    ws.title = SHEET
    ws.append(["Codigo", "Descripcion", "Stock", "Punto Reorden", "Costo"])
    for fila in filas:
        ws.append(list(fila))
    if cierre is not None:
        ws.append([cierre, "", sum(f[2] for f in filas), sum(f[3] for f in filas), None])
    wb.save(path)
    return path


def test_la_fila_total_no_entra_como_sku(tmp_path):
    payload = job.prepare(str(_planilla(tmp_path / "p.xlsx")), {})

    assert [r.sku for r in payload["rows"]] == ["00412", "00122", "01004"]
    assert payload["n_total_rows"] == 1


def test_la_fila_total_no_genera_una_orden(tmp_path):
    report = job.run(job.prepare(str(_planilla(tmp_path / "p.xlsx")), {}))

    assert "TOTAL" not in report.restock
    assert report.total_restock == 195.0 + 112.0 + 490.0
    escrituras = sorted(c.field for c in report.changeset.changes if not c.is_noop)
    assert escrituras == ["F1", "F2", "F3", "F4"]  # F5 es la fila TOTAL


def test_el_reporte_declara_la_fila_total_descartada(tmp_path):
    report = job.run(job.prepare(str(_planilla(tmp_path / "p.xlsx")), {}))

    assert report.n_total_rows == 1
    assert "1 TOTAL row(s) excluded" in report.summary


def test_una_etiqueta_de_cierre_en_castellano_tambien_se_descarta(tmp_path):
    payload = job.prepare(str(_planilla(tmp_path / "p.xlsx", cierre="Total general")), {})

    assert payload["n_total_rows"] == 1
    assert len(payload["rows"]) == 3


def test_un_sku_que_solo_contiene_la_palabra_total_se_conserva(tmp_path):
    filas = FILAS + (("TOTAL-500", "Kit Total Care", 10, 40, 5.0),)
    payload = job.prepare(str(_planilla(tmp_path / "p.xlsx", filas, cierre=None)), {})

    assert "TOTAL-500" in [r.sku for r in payload["rows"]]
    assert payload["n_total_rows"] == 0


def test_sin_fila_total_el_resumen_no_la_menciona(tmp_path):
    report = job.run(job.prepare(str(_planilla(tmp_path / "p.xlsx", cierre=None)), {}))

    assert report.n_total_rows == 0
    assert "TOTAL row" not in report.summary


def test_prepare_entrega_el_mapa_completo_de_columnas(tmp_path):
    payload = job.prepare(str(_planilla(tmp_path / "p.xlsx")), {})

    assert payload["columns"] == {"sku": "A", "stock": "C", "rop": "D", "cost": "E"}
