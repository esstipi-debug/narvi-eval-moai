"""El Pre-Flight de punta a punta: de los archivos al informe.

La planilla se lee como la lee el cockpit (``excel_replenishment_job.prepare``); un CSV de stock,
con los mismos candidatos de columna. Recepciones y demanda, con ``jobs.intake.load_table``,
igual que ``/api/demo-gap-value``.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pandas as pd
import pytest
from openpyxl import Workbook

from src.planilla_mirror import STATE_ALERT, STATE_OK
from src.preflight import (
    BLOQUEO,
    ERROR_MEDIDO,
    N1,
    N2,
    N3,
    N4,
    N5,
    N6A,
    N6B,
    NO_EVALUADO,
    NO_SE_PUEDE_AFIRMAR,
)
from src.preflight.muestra import generar_muestra
from webapp import cockpit_samples as samples
from webapp.demo_lead_time_scan import to_deliveries
from webapp.preflight import leer_stock, run_preflight


def _muestra(tmp_path: Path, sample_id: str) -> Path:
    (tmp_path / sample_id).mkdir()
    return samples.build_sample(sample_id, tmp_path / sample_id)


def _csv(path: Path, texto: str) -> Path:
    path.write_text(texto, encoding="utf-8")
    return path


def test_la_planilla_con_trampas_sin_maestro_no_puede_afirmar(tmp_path):
    ruta = _muestra(tmp_path, "trampas")

    informe = run_preflight(ruta)

    assert informe.veredicto == NO_SE_PUEDE_AFIRMAR
    assert informe.hallazgo(N1).estado == STATE_OK
    assert informe.hallazgo(N3).estado == NO_EVALUADO
    (archivo,) = informe.archivos
    assert (archivo.rol, archivo.nombre) == ("stock", ruta.name)
    assert archivo.sha256 == hashlib.sha256(ruta.read_bytes()).hexdigest()
    assert "TOTAL" in archivo.nota  # la fila de cierre de la planilla


def test_la_politica_dice_el_modo_y_sus_parametros(tmp_path):
    informe = run_preflight(_muestra(tmp_path, "cobertura"), cover_periods=6.0)

    assert "cobertura" in informe.politica and "6" in informe.politica
    assert dict(informe.parametros)["cover_periods"] == 6.0


def test_un_csv_lee_el_negativo_y_deja_afuera_el_formato_contable(tmp_path):
    ruta = _csv(tmp_path / "stock.csv",
                "Codigo,Stock,Demanda Semanal,Costo Unitario\n"
                "00412,-40,12.5,2\nA-2,(40),5,1\nA-3,40-,5,1\nA-4,30,5,1\nTOTAL,100,,\n")

    payload = leer_stock(ruta)
    informe = run_preflight(ruta)

    assert [r.sku for r in payload["rows"]] == ["00412", "A-4"]  # el codigo conserva sus ceros
    assert (payload["n_skipped_rows"], payload["n_total_rows"]) == (2, 1)
    assert informe.hallazgo(N1).conteo == 1
    assert informe.medida.unidades.valor == 40.0
    assert "2 fila(s) con stock no numérico" in informe.archivos[0].nota


def test_un_csv_en_punto_de_reorden_y_sin_columna_de_senal_falla_con_mensaje(tmp_path):
    rop = _csv(tmp_path / "rop.csv", "SKU,Existencias,Punto de Reorden\nA,5,10\n")
    sin_senal = _csv(tmp_path / "mal.csv", "SKU,Existencias\nA,5\n")

    assert leer_stock(rop)["mode"] == "reorder-point"
    with pytest.raises(ValueError, match="punto de reorden"):
        leer_stock(sin_senal)


def test_codigo_repetido_bloquea(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.append(["Codigo", "Stock", "Punto Reorden"])
    ws.append(["A-1", 3, 10])
    ws.append(["A-1", 4, 10])
    wb.save(tmp_path / "dup.xlsx")
    csv = _csv(tmp_path / "dup.csv", "Codigo,Stock,Punto Reorden\nA-1,3,10\nA-1,4,10\n")

    for ruta in (tmp_path / "dup.xlsx", csv):
        informe = run_preflight(ruta)
        assert informe.hallazgos[0].clase == BLOQUEO and informe.hallazgos[0].bloquea
        assert informe.hallazgo(N1).estado == NO_EVALUADO
        assert informe.veredicto == NO_SE_PUEDE_AFIRMAR
        assert informe.medida.unidades.valor is None


def test_el_maestro_en_csv_conserva_los_ceros_y_cruza_con_el_stock(tmp_path):
    stock = _csv(tmp_path / "stock.csv", "Codigo,Stock,Demanda Semanal,Costo\n00412,5,1,2\n00455,5,1,2\n")
    maestro = _csv(tmp_path / "maestro.csv", "sku,lead_time_days,proveedor\n00412,30,P1\n00999,0,P2\n")

    informe = run_preflight(stock, maestro=maestro)

    n3 = informe.hallazgo(N3)
    assert set(n3.muestras) == {"stock: 00455", "maestro: 00999"}
    assert informe.hallazgo(N5).conteo == 1  # el 0 de 00999


def test_n4_cuenta_lo_mismo_que_to_deliveries(tmp_path):
    texto = ("po_id,supplier,product_id,order_date,receipt_date,declared_lead_time_days\n"
             "1,P1,A,2025-01-10,2025-01-20,10\n2,P1,A,2025-02-10,2025-02-01,10\n"
             "3,,A,2025-03-10,2025-03-01,10\n4,P2,B,2025-03-10,no-es-fecha,10\n"
             "5,P2,B,2025-04-10,2025-04-10,10\n6,P2,B,2025-05-10,2025-04-30,10\n")
    recepciones = _csv(tmp_path / "rec.csv", texto)
    stock = _csv(tmp_path / "stock.csv", "Codigo,Stock,Demanda Semanal,Costo\nA,5,1,2\n")

    informe = run_preflight(stock, recepciones=recepciones)

    _grupos, descartes = to_deliveries(pd.read_csv(recepciones))
    assert informe.hallazgo(N4).conteo == descartes["plazo_negativo"] == 2
    assert informe.hallazgo(N4).metrica("plazo_cero").dato.valor == 1.0


def test_la_muestra_completa_evalua_las_siete_clases(tmp_path):
    rutas = generar_muestra(tmp_path / "muestra", filas=120, semilla=7)

    informe = run_preflight(rutas["stock"], maestro=rutas["maestro"], recepciones=rutas["recepciones"],
                            demanda=rutas["demanda"])

    assert all(informe.hallazgo(c).evaluado for c in (N1, N2, N3, N4, N5, N6A, N6B))
    assert informe.veredicto == ERROR_MEDIDO
    assert informe.hallazgo(N1).estado == STATE_ALERT and informe.medida.unidades.valor > 0
    assert informe.hallazgo(N6A).conteo >= 4  # la muestra copia un plazo en casi todos los proveedores
    caja = informe.hallazgo(N6B).metrica("caja_liberable").dato
    assert caja.chip == "medido"
    assert [a.rol for a in informe.archivos] == ["stock", "maestro", "recepciones", "demanda"]


def test_la_plata_de_la_brecha_tiene_tope_y_lo_dice(tmp_path, monkeypatch):
    from webapp import preflight

    monkeypatch.setattr(preflight, "MAX_SKU_BRECHA", 1)
    rutas = generar_muestra(tmp_path / "m", filas=40, semilla=7)

    informe = run_preflight(rutas["stock"], recepciones=rutas["recepciones"], demanda=rutas["demanda"])

    n6b = informe.hallazgo(N6B)
    assert n6b.conteo >= 1
    assert n6b.metrica("caja_liberable").dato.valor is None
    assert "pone en plata hasta 1" in n6b.detalle


def test_sin_demanda_la_brecha_se_cuenta_y_su_plata_no_se_mide(tmp_path):
    rutas = generar_muestra(tmp_path / "m", filas=40, semilla=7)

    n6b = run_preflight(rutas["stock"], recepciones=rutas["recepciones"]).hallazgo(N6B)

    assert n6b.evaluado and n6b.conteo >= 1
    assert n6b.metrica("exposicion").dato.valor is None
    assert "historial de demanda" in n6b.detalle


def test_la_muestra_es_la_misma_con_la_misma_semilla(tmp_path):
    a = generar_muestra(tmp_path / "a", filas=50, semilla=3)
    b = generar_muestra(tmp_path / "b", filas=50, semilla=3)

    for rol in ("stock", "maestro", "recepciones", "demanda"):
        assert a[rol].read_bytes() == b[rol].read_bytes()


def test_la_muestra_en_xlsx_se_lee_como_una_planilla(tmp_path):
    rutas = generar_muestra(tmp_path / "x", filas=40, semilla=5, formato="xlsx")

    assert rutas["stock"].suffix == ".xlsx"
    assert leer_stock(rutas["stock"])["mode"] == "demand-cover"


def test_un_archivo_que_no_existe_levanta_file_not_found(tmp_path):
    with pytest.raises(FileNotFoundError):
        run_preflight(tmp_path / "no-esta.csv")
