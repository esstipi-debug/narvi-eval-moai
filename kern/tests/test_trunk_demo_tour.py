"""El tour del orbe narra el reporte que se abrio, no el de la demo.

Con planillas en frio no hay choques ni mesa: el tour salta esos petalos y
cuenta las reglas y desvios de ese dossier, y los atajos no ofrecen un choque
que no existe. Tour y atajos son JavaScript, asi que se corren en node con
las mismas traducciones que lleva el HTML.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import trunk_demo
from webapp import trunk_demo_ui

REPO_ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="el tour es JavaScript y necesita node")


def _correr_js(llamada: str, tmp_path: Path):
    """Corre una llamada del tour en node y devuelve su resultado."""
    # _ui_js_translations() abre la funcion que envuelve el script del HTML;
    # aca se cierra despues de imprimir el resultado.
    script = (
        trunk_demo_ui._ui_js_translations()
        + trunk_demo_ui._ui_js_tour()
        + "\n  process.stdout.write(JSON.stringify("
        + llamada
        + "));\n})();\n"
    )
    path = tmp_path / "tour.js"
    path.write_text(script, encoding="utf-8")
    run = subprocess.run(
        [NODE, str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _tour_steps(report: dict, tmp_path: Path) -> list[dict]:
    return _correr_js("buildTourSteps(" + json.dumps(report) + ")", tmp_path)


def _atajos(report: dict, en_petalo: bool, tmp_path: Path) -> list[str]:
    """Atajos del orbe con un petalo abierto o con el abanico completo."""
    vista = "true" if en_petalo else "false"
    return _correr_js("buildOrbPrompts(" + json.dumps(report) + ", " + vista + ")", tmp_path)


def _respuestas(report: dict, tmp_path: Path) -> dict:
    """Respuestas del orbe que dependen solo del reporte (T15 con 0 de 5 controles marcados)."""
    return _correr_js(
        "(function (R) { return {"
        " t15: orbT15Answer(R, 0, 5),"
        " sinDatos: orbSinDatosAnswer(R),"
        " porDefecto: orbFallbackAnswer(R),"
        " boveda: orbVaultAnswer(R)"
        " }; })(" + json.dumps(report) + ")",
        tmp_path,
    )


def _reporte_planillas_minimas(tmp_path: Path) -> dict:
    stock_csv = tmp_path / "stock.csv"
    demand_csv = tmp_path / "demand.csv"
    stock_csv.write_text(
        "product_id,on_hand,daily_demand,unit_cost\nSKU-CSV-1,180,6.0,10.0\n",
        encoding="utf-8",
    )
    demand_csv.write_text(
        "date,product_id,quantity,price,unit_cost\n"
        "2026-10-01,SKU-CSV-1,60,15.0,10.0\n"
        "2026-10-11,SKU-CSV-1,60,15.0,10.0\n",
        encoding="utf-8",
    )
    report, _envelopes, _vault = trunk_demo.build_cold_csv_bundle(stock_csv=stock_csv, demand_csv=demand_csv)
    return report


def test_tour_con_planillas_salta_arena_y_mesa_y_cuenta_sus_reglas(tmp_path: Path):
    steps = _tour_steps(_reporte_planillas_minimas(tmp_path), tmp_path)

    assert [s["tab"] for s in steps] == ["resumen", "dag", "nivel0", "eventos"]
    assert [s["title"].split(" · ")[0] for s in steps] == [f"Paso {i} de 4" for i in range(1, 5)]
    # applyTourStep abre un choque si shockIdx no es null: sin arena, ninguno lo trae.
    assert all(s["shockIdx"] is None for s in steps)
    leyes = steps[1]
    # Sin alertas, el tour enfoca la primera regla sin datos (no L2, como la demo).
    assert leyes["law"] == "L1_MASA_FISICA"
    # Con stock y ventas solo se evalua L4; las otras 6 quedan sin datos.
    assert re.search(r"\b6 de 7\b", leyes["msg"])
    todo = " ".join(s["msg"] for s in steps)
    # 11.00 y 8.00 son el P90 y la cobertura de la demo.
    assert "11.00" not in todo
    assert "8.00" not in todo
    # Sin planilla de recepciones no hay desvios de proveedores que contar.
    assert "desvio" not in steps[2]["msg"]


def test_tour_con_reporte_incompleto_no_se_cae_ni_inventa_ceros(tmp_path: Path):
    # El tour se arma al cargar la pagina: si falla, la pagina entera queda sin script.
    # Reporte armado a mano: sin verdicts, sin opciones, sin dossier de Nivel 0 y con
    # una asercion de auditoria sin nombre.
    report = {
        "primary_dossier": {"verdicts": [], "pr1_paths": []},
        "shocks": [],
        "negotiation_mesa": None,
        "level0_negotiation_audit": {"assertions": [{"status": "VIOLATIONS", "finding_count": 2}]},
        "event_stream": {"envelope_count": 1, "verified_errors": []},
    }
    steps = _tour_steps(report, tmp_path)

    assert [s["tab"] for s in steps] == ["resumen", "dag", "nivel0", "eventos"]
    assert steps[1]["law"] is None
    nivel0 = steps[2]["msg"]
    # Sin dossier de Nivel 0 no hay conteo de reglas: decir "0" seria inventar un cero.
    assert not re.search(r"\b0 regla", nivel0)
    assert re.search(r"\b2 desvio", nivel0)


def test_tour_con_recepciones_cuenta_los_desvios_de_esa_corrida(tmp_path: Path):
    report, _envelopes, _vault = trunk_demo.build_cold_csv_bundle(
        stock_csv=REPO_ROOT / "data" / "sample_stock_snapshot.csv",
        demand_csv=REPO_ROOT / "data" / "sample_pricing.csv",
        receipts_csv=REPO_ROOT / "data" / "sample_receipts_portfolio.csv",
    )
    steps = _tour_steps(report, tmp_path)

    assert [s["tab"] for s in steps] == ["resumen", "dag", "nivel0", "eventos"]
    nivel0 = steps[2]
    # Las 7 reglas quedan sin datos y NEG_L0_2 marca 4 proveedores con plazos desviados.
    assert re.search(r"\b7 regla", nivel0["msg"])
    assert re.search(r"\b4 desvio", nivel0["msg"])


def test_tour_de_la_demo_recorre_los_seis_petalos_con_sus_cifras(tmp_path: Path):
    report, _envelopes, _vault = trunk_demo.build_demo_bundle(seed=20261123)
    steps = _tour_steps(report, tmp_path)

    assert [s["tab"] for s in steps] == ["resumen", "dag", "arena", "mesa", "nivel0", "eventos"]
    assert [s["title"].split(" · ")[0] for s in steps] == [f"Paso {i} de 6" for i in range(1, 7)]
    # La opcion recomendada del reporte es el status quo, con puntaje 4.0.
    assert "No hacer nada" in steps[0]["msg"]
    assert "4.0" in steps[0]["msg"]
    # L2 es la primera alerta: P90 de 11.00 d contra 8.00 d de cobertura.
    assert steps[1]["law"] == "L2_TIEMPO_COBERTURA"
    assert "11.00" in steps[1]["msg"]
    assert "8.00" in steps[1]["msg"]
    assert steps[2]["shockIdx"] == 0
    assert "SHOCK-1" in steps[2]["msg"]
    assert re.search(r"\b5 contratos\b", steps[3]["msg"])
    # Nivel 0 de la demo: 6 reglas sin datos y 4 desvios de plazos.
    assert re.search(r"\b6 regla", steps[4]["msg"])
    assert re.search(r"\b4 desvio", steps[4]["msg"])


def test_los_atajos_ofrecen_arena_y_mesa_solo_si_el_reporte_las_trae(tmp_path: Path):
    demo, _envelopes, _vault = trunk_demo.build_demo_bundle(seed=20261123)
    assert "¿Que pasa en SHOCK-1?" in _atajos(demo, True, tmp_path)
    assert "¿Cuanto ahorra el tronco acoplado?" in _atajos(demo, False, tmp_path)
    assert "¿Que falta para aprobar en T15?" in _atajos(demo, False, tmp_path)

    # Con planillas no hay choques ni mesa: esos atajos llevaban a "no disponible"
    # o a la Mesa vacia.
    planillas = _reporte_planillas_minimas(tmp_path)
    assert _atajos(planillas, True, tmp_path) == [
        "Siguiente paso del tour",
        "¿Que esta bloqueando esta decision?",
        "Abanico completo",
    ]
    assert _atajos(planillas, False, tmp_path) == [
        "Guiame paso a paso (Tour)",
        "¿Que esta bloqueando esta decision?",
        "¿Por que hay reglas Sin datos?",
    ]


def test_las_respuestas_del_orbe_con_planillas_no_hablan_de_la_demo(tmp_path: Path):
    r = _respuestas(_reporte_planillas_minimas(tmp_path), tmp_path)

    # T15: sin mesa no hay lista de 5 controles, y esta corrida es de solo lectura.
    assert "de 5" not in r["t15"]["text"]
    assert "solo lectura" in r["t15"]["text"]
    assert all(a.get("nav") != "mesa" for a in r["t15"]["actions"])
    # Sin recepciones cargadas no hay auditoria que de "0 desvios".
    assert "0 desvio" not in r["sinDatos"]["text"]
    # La respuesta por defecto no nombra los bloqueos ni los choques de la demo.
    assert "L2" not in r["porDefecto"]["text"]
    assert "SHOCK" not in r["porDefecto"]["text"]
    assert all("L2_TIEMPO_COBERTURA" not in str(a.get("nav")) for a in r["porDefecto"]["actions"])
    # Sin mesa no hay reserva privada ni intentos bloqueados que contar.
    assert "intentos" not in r["boveda"]["text"]


def test_las_respuestas_del_orbe_en_la_demo_leen_su_reporte(tmp_path: Path):
    demo, _envelopes, _vault = trunk_demo.build_demo_bundle(seed=20261123)
    r = _respuestas(demo, tmp_path)

    assert "0 de 5" in r["t15"]["text"]
    assert r["t15"]["actions"][0]["nav"] == "mesa"
    assert re.search(r"\b4 desvio", r["sinDatos"]["text"])
    # Las alertas de la demo son L2 y L7; el boton lleva a la primera.
    assert "L2 y L7" in r["porDefecto"]["text"]
    assert r["porDefecto"]["actions"][1]["nav"] == "dag:L2_TIEMPO_COBERTURA"
    # La mesa de la demo dejo 1 intento de inyeccion en cuarentena.
    assert re.search(r"\b1 intento", r["boveda"]["text"])
