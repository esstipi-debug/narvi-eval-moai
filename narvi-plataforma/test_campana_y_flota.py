"""TDD tests for Slice 5B: 6-decision Ensayo campaign (Kern+Sting+Mesa) & Agent Fleet view."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

import armar
import escenas
import recolectar_eventos

AQUI = Path(__file__).resolve().parent
KERN = Path(os.environ.get("NARVI_KERN_PATH") or str(AQUI.parent / "kern"))
SEAM = Path(os.environ.get("NARVI_SEAM_PATH") or str(AQUI.parent / "erp-control-seam"))
CLAVES_DE_DINERO = {
    "costo",
    "costo_unitario",
    "valor_pedido",
    "precio",
    "unit_cost",
    "price",
    "investment",
    "cycle_investment",
    "ss_investment",
    "provisional_investment",
    "lot_penalty_usd",
}
MONEDA = r"USD|CLP|US\$|€|\$\s?\d|\d\s*(?:pesos|dólares)\b"


def _claves(x) -> set[str]:
    if isinstance(x, dict):
        return set(x) | set().union(*(_claves(v) for v in x.values()))
    if isinstance(x, list):
        return set().union(*(_claves(v) for v in x)) if x else set()
    return set()


def test_campana_operativa_real_runs_6_decisions_on_live_kern_sting_mesa() -> None:
    if not KERN.exists() or not SEAM.exists():
        pytest.skip("Kern or erp-control-seam not present on disk")

    if str(KERN) not in sys.path:
        sys.path.insert(0, str(KERN))
    motor = escenas.motor_de_kern()
    productos = [
        escenas.Producto(
            sku="SKU-104",
            stock=60.0,
            diaria=6.0,
            proveedor="P1",
            lead_semanas=2,
            costo=60.0,
            precio=100.0,
            en_camino=({"unidades": 40.0, "semanas_para_lo_prometido": 2, "vencido_semanas": 0},),
        )
    ]
    proveedores = {"P1": {"entregas": 20, "entregas_tarde": 4, "atraso_cuando_se_atrasa_semanas": 1}}

    campana = escenas.campana_operativa(motor, productos, proveedores, tope_dias=45.0, seam_repo=SEAM)
    assert len(campana["decisiones"]) == 6
    motores = {d["motor"] for d in campana["decisiones"]}
    assert "Kern" in motores
    assert "Sting" in motores
    assert "Mesa de Negociación" in motores
    for dec in campana["decisiones"]:
        assert len(dec["opciones"]) == 2
        assert dec["sku"] == "SKU-104"
        for op in dec["opciones"]:
            assert op["clave"] in ("gobernada", "sin_freno")
            assert isinstance(op["impacto_irb12"], int)
            assert isinstance(op["captura_bps"], int)
            assert isinstance(op["margen_neto_bps"], int)

    # Zero money keys or currency symbols!
    assert _claves(campana) & CLAVES_DE_DINERO == set()
    assert re.findall(MONEDA, json.dumps(campana, ensure_ascii=False)) == []


def test_recolector_y_lector_producen_bloque_flota_agentes_sin_sellos(tmp_path: Path) -> None:
    if not KERN.exists() or not SEAM.exists():
        pytest.skip("Kern or erp-control-seam not present on disk")
    salida = tmp_path / "eventos.json"
    carpeta = tmp_path / "flujos"
    code = recolectar_eventos.main(["--salida", str(salida), "--carpeta-flujos", str(carpeta)])
    assert code == 0

    texto = salida.read_text(encoding="utf-8")
    assert '"seal"' not in texto
    datos = json.loads(texto)
    assert "flota_agentes" in datos
    assert len(datos["flota_agentes"]) >= 2
    assert "vigilancia_controles" in datos
    ctrl = datos["vigilancia_controles"]
    assert ctrl["irb12_score"] is not None
    assert ctrl["canarios_tasa_bps"] <= 500
    assert ctrl["docs_bloqueados"] >= 1
    assert ctrl["pausas_cobranza"] >= 1

    assert "limites_gobernanza" in datos
    lim = datos["limites_gobernanza"]
    assert len(lim["despliegue"]) >= 3
    assert len(lim["turnos"]) >= 2
    assert len(lim["candados"]) >= 2
    res = lim["resumen"]
    assert res["workflows_degradados"] >= 1
    assert res["workflows_topados"] >= 1
    assert res["turnos_frenados"] >= 1
    assert res["turnos_saturados"] >= 1
    assert res["candados_activos"] >= 1
    assert res["sobrescrituras_bloqueadas"] >= 1
    claves_turnos = _claves(lim["turnos"])
    assert claves_turnos & {"user", "user_id", "operator_id", "person_id", "employee_id", "usuario", "nombre", "name", "email"} == set()


def test_pagina_armada_muestra_campana_ensayo_y_flota_agentes() -> None:
    escenas_js = (AQUI / "fuentes" / "escenas.js").read_text(encoding="utf-8")
    plat_js = (AQUI / "fuentes" / "plataforma.js").read_text(encoding="utf-8")
    datos_js = (AQUI / "fuentes" / "datos.js").read_text(encoding="utf-8")
    escenas_css = (AQUI / "fuentes" / "escenas.css").read_text(encoding="utf-8")
    assert "Campaña operativa" in escenas_js
    assert "Flota de agentes" in plat_js
    assert "limitesGobernanza" in datos_js
    assert "Límites de gobernanza en vivo" in plat_js
    assert "Nivel de despliegue (L0–L5)" in plat_js
    assert "Carga por turno (solo turno)" in plat_js
    assert "Candados de intervención" in plat_js
    assert "THROTTLED_DIGEST" in plat_js and "SATURATED_PAUSE" in plat_js

    # Tema oscuro siempre: el bloque .plat-gov fuerza paleta oscura y nunca introduce superficies claras
    gov_css = escenas_css[escenas_css.index(".plat-gov"):escenas_css.index("@media (max-width: 760px)")]
    assert "--surface: #121828" in gov_css
    assert "--ink: #f4f6fb" in gov_css
    assert not re.search(r"#fff\b|#ffffff\b|\bwhite\b|color-scheme:\s*light", gov_css, re.IGNORECASE)

    html = armar.armar()
    assert "Flota de agentes" in html
    assert "Campaña operativa" in html
    assert "Límites de gobernanza en vivo" in html
    assert not re.search(r"\bNaN\b", html)
