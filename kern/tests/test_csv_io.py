"""Un CSV chileno real -- ``;``, cp1252 -- fallaba con un error de codec crudo.

08-MEDICION.md §8 lo midio: 55 llamadas a ``pd.read_csv`` en ``src/ jobs/ webapp/
scm_agent/``, cero con ``encoding=`` o ``sep=``. El caso concreto: un Excel
guardado como "CSV (delimitado por comas)" en un Windows en espanol usa ``;``
como separador y cp1252 como codificacion, porque la coma decimal ya esta
ocupada. ``pd.read_csv`` por defecto ni sniffea el separador ni prueba otra
codificacion -- lanza directo.
"""
from __future__ import annotations

import pandas as pd
import pytest

from src.csv_io import read_csv_robust


def test_csv_estandar_utf8_coma_sigue_funcionando(tmp_path):
    p = tmp_path / "ventas.csv"
    p.write_text("product_id,quantity\nSKU-1,10\nSKU-2,5\n", encoding="utf-8")

    df = read_csv_robust(p)

    assert list(df.columns) == ["product_id", "quantity"]
    assert df["quantity"].tolist() == [10, 5]


def test_csv_chileno_punto_y_coma_cp1252_se_lee_sin_mangling(tmp_path):
    p = tmp_path / "export_chileno.csv"
    contenido = "Código;Descripción;Cantidad\nA-01;Válvula de repuesto;12\n"
    p.write_bytes(contenido.encode("cp1252"))

    df = read_csv_robust(p)

    assert list(df.columns) == ["Código", "Descripción", "Cantidad"]
    assert df.loc[0, "Descripción"] == "Válvula de repuesto"
    assert df.loc[0, "Cantidad"] == 12


def test_csv_utf8_con_bom_no_deja_el_bom_pegado_a_la_primera_columna(tmp_path):
    p = tmp_path / "con_bom.csv"
    p.write_bytes("product_id,quantity\nSKU-1,1\n".encode("utf-8-sig"))

    df = read_csv_robust(p)

    assert list(df.columns) == ["product_id", "quantity"]


def test_sep_explicito_no_se_sobrescribe_con_el_sniffer(tmp_path):
    # Contenido separado por coma, pero pedido con `;` a proposito: el caller
    # que ya sabe su separador tiene que poder forzarlo.
    p = tmp_path / "raro.csv"
    p.write_text("a;b\n1;2\n", encoding="utf-8")

    df = read_csv_robust(p, sep=";")

    assert list(df.columns) == ["a", "b"]


def test_un_archivo_realmente_malformado_sigue_fallando_visible():
    # No hay que tragarse errores genuinos -- solo ampliar que cuenta como legible.
    with pytest.raises((pd.errors.EmptyDataError, OSError)):
        read_csv_robust("no_existe_este_archivo.csv")


# -- read_client_csv: el lector de los jobs (plan 003-frontera-determinista, PR-1b) ------
#
# `read_csv_robust` de arriba adivina el separador; `read_client_csv` NO: un CSV con `;`
# casi siempre trae coma decimal y punto de miles (`1.234` se leeria 1,234 y `12,5`
# quedaria como texto), asi que aceptarlo sin leer los numeros en ese formato convierte un
# rechazo claro en un error silencioso de 1.000 veces. Se RECHAZA nombrando el separador.
# Lo que si hace es no morir con el error crudo de decodificacion de un export Windows-1252.

import tempfile  # noqa: E402
from pathlib import Path  # noqa: E402

from hypothesis import given  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from src.csv_io import ForeignSeparatorError, read_client_csv  # noqa: E402

_NOMBRE = st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=8)
_CELDA = st.one_of(
    st.integers(-10_000, 10_000).map(str),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=6),
)


@st.composite
def _tabla(draw) -> tuple[list[str], list[list[str]]]:
    encabezados = draw(st.lists(_NOMBRE, min_size=2, max_size=5, unique=True))
    filas = draw(st.lists(st.lists(_CELDA, min_size=len(encabezados), max_size=len(encabezados)),
                          min_size=1, max_size=4))
    return encabezados, filas


def _escribir(texto: str, encoding: str = "utf-8") -> Path:
    ruta = Path(tempfile.mkdtemp()) / "datos.csv"
    ruta.write_bytes(texto.encode(encoding))
    return ruta


def _csv(encabezados, filas, sep: str) -> str:
    return "\n".join(sep.join(f) for f in [encabezados, *filas]) + "\n"


@given(_tabla())
def test_p6_lo_que_pandas_lee_en_varias_columnas_sale_identico(tabla):
    ruta = _escribir(_csv(*tabla, sep=","))

    pd.testing.assert_frame_equal(read_client_csv(ruta), pd.read_csv(ruta))


@given(_tabla(), st.sampled_from([(";", "semicolon"), ("\t", "tab"), ("|", "pipe")]))
def test_p6_un_csv_con_otro_separador_se_rechaza_nombrandolo(tabla, separador):
    sep, nombre = separador
    ruta = _escribir(_csv(*tabla, sep=sep))

    with pytest.raises(ForeignSeparatorError, match=nombre):
        read_client_csv(ruta)


def test_el_rechazo_dice_como_exportar_y_es_un_value_error():
    ruta = _escribir("producto;cantidad\nA;1\n")

    with pytest.raises(ValueError) as exc:
        read_client_csv(ruta)

    assert "comma" in str(exc.value)


def test_un_export_windows_1252_se_lee_en_vez_de_morir_decodificando():
    ruta = _escribir("producto,cantidad,descripción\nA,1,camión\n", encoding="cp1252")

    with pytest.raises(UnicodeDecodeError):
        pd.read_csv(ruta)
    leido = read_client_csv(ruta)

    assert list(leido.columns) == ["producto", "cantidad", "descripción"]
    assert leido.loc[0, "descripción"] == "camión"


def test_un_separador_pedido_a_proposito_se_respeta():
    ruta = _escribir("a;b\n1;2\n")

    assert list(read_client_csv(ruta, sep=";").columns) == ["a", "b"]


def test_una_sola_columna_de_verdad_no_es_un_separador_ajeno():
    ruta = _escribir("producto\nA\nB\n")

    assert list(read_client_csv(ruta).columns) == ["producto"]


def test_los_jobs_leen_con_el_lector_del_cliente():
    """Los 50 `pd.read_csv` de jobs/ pasaron a `read_client_csv`: uno nuevo, falla aca."""
    import ast

    raiz = Path(__file__).resolve().parents[1]
    sueltos = []
    for ruta in sorted((raiz / "jobs").glob("*.py")):
        for nodo in ast.walk(ast.parse(ruta.read_text(encoding="utf-8"))):
            if (isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Attribute)
                    and nodo.func.attr == "read_csv" and isinstance(nodo.func.value, ast.Name)
                    and nodo.func.value.id == "pd"):
                sueltos.append(f"jobs/{ruta.name}:{nodo.lineno}")

    assert not sueltos, f"pd.read_csv directo en jobs/ (usa src.csv_io.read_client_csv): {sueltos}"
