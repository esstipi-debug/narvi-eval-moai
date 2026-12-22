"""El catalogo de intenciones del cockpit: dato que se valida al cargar, y una lectura de frase que
no adivina. Una frase que no coincide, o que empata, no elige vista: devuelve candidatas.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.decision_intents import BLOQUES, cargar_catalogo, match_intent


def _catalogo(tmp_path: Path, texto: str) -> Path:
    ruta = tmp_path / "intents.yaml"
    ruta.write_text(texto, encoding="utf-8")
    return ruta


_DOS = """
version: 1
intenciones:
  - id: a
    pregunta: "A"
    palabras: [pedido, compra]
    bloques: [preflight]
  - id: b
    pregunta: "B"
    palabras: [pedido, liquidar]
    bloques: [enlace]
    enlace: /decisiones
    calculadora: Liquidar stock
"""


def test_el_catalogo_del_repo_carga_y_trae_las_dos_vistas_de_la_planilla():
    catalogo = cargar_catalogo()

    ids = [i.id for i in catalogo]
    assert ids[:2] == ["reponer_planilla", "aprobar_compra"]
    assert all(set(i.bloques) <= set(BLOQUES) for i in catalogo)
    compra = next(i for i in catalogo if i.id == "aprobar_compra")
    assert compra.bloques == ("preflight", "tarjeta_compra", "bandeja_t2")
    assert all(i.enlace for i in catalogo if "enlace" in i.bloques)


@pytest.mark.parametrize("defecto, mensaje", [
    (_DOS.replace("bloques: [preflight]", "bloques: [grafico_magico]"), "bloque"),
    (_DOS.replace("id: b", "id: a"), "repetido"),
    (_DOS.replace("    enlace: /decisiones\n", ""), "enlace"),
    (_DOS.replace("palabras: [pedido, compra]", "palabras: [orden de compra]"), "palabra"),
    (_DOS.replace("version: 1", "version: 2"), "version"),
    (_DOS.replace("bloques: [preflight]", "bloques: []"), "bloque"),
])
def test_un_catalogo_mal_escrito_falla_cerrado(tmp_path, defecto, mensaje):
    with pytest.raises(ValueError, match=mensaje):
        cargar_catalogo(_catalogo(tmp_path, defecto))


def test_un_yaml_roto_falla_cerrado_con_valueerror(tmp_path):
    # La pagina contesta 503 ante un ValueError; un error de YAML suelto seria un 500 sin explicacion.
    with pytest.raises(ValueError, match="catalogo"):
        cargar_catalogo(_catalogo(tmp_path, "version: 1\nintenciones: [a, b\n"))


def test_una_frase_con_una_sola_intencion_la_elige():
    coincidencia = match_intent("Quiero aprobar esta compra", cargar_catalogo())

    assert coincidencia.elegida is not None and coincidencia.elegida.id == "aprobar_compra"


def test_tildes_mayusculas_y_plurales_no_cambian_la_lectura():
    coincidencia = match_intent("¿Qué REPOSICIÓN hago? Veo faltantes", cargar_catalogo())

    assert coincidencia.elegida is not None and coincidencia.elegida.id == "reponer_planilla"


def test_un_empate_no_elige_y_devuelve_las_candidatas(tmp_path):
    coincidencia = match_intent("revisar este pedido", cargar_catalogo(_catalogo(tmp_path, _DOS)))

    assert coincidencia.elegida is None
    assert [i.id for i in coincidencia.candidatas] == ["a", "b"]
    assert "empate" in coincidencia.motivo


def test_una_frase_sin_coincidencia_no_elige(tmp_path):
    coincidencia = match_intent("hola, buen dia", cargar_catalogo())

    assert coincidencia.elegida is None and coincidencia.candidatas == ()
    assert coincidencia.motivo


def test_una_palabra_dentro_de_otra_no_cuenta():
    # "compras" es plural de compra; "comprado" no es la palabra "compra".
    assert match_intent("compras de la semana", cargar_catalogo()).elegida.id == "aprobar_compra"
    assert match_intent("lo comprado", cargar_catalogo()).elegida is None
