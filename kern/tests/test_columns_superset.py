"""`src.columns.pick_column` es un superconjunto de lo que habia: propiedades.

Plan ``specs/003-frontera-determinista/plan.md`` (PR-1a, propiedades P1-P5 de 4.3). Una
propiedad es una regla que tiene que valer siempre; Hypothesis genera cientos de casos y
busca el que la rompe. El perfil de la suite (``tests/conftest.py``) la vuelve
determinista: los mismos casos en cada corrida.

El oraculo son las dos funciones viejas, copiadas TAL CUAL abajo -- la que estaba repetida
en 34 jobs y la de ``abc_xyz_job`` / ``excess_obsolete_job`` con su respaldo de alias --:
si la vieja elige una columna, la nueva elige la MISMA. Donde la vieja no encontraba nada,
la nueva puede encontrar un encabezado que normaliza igual que un candidato, o levantar un
error que lo nombra; nunca otra cosa.
"""

from __future__ import annotations

import ast
import unicodedata
from pathlib import Path

import pandas as pd
import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from src.columns import MIN_NORMALIZED_LEN, AmbiguousColumnError, normalize_header, pick_column

RAIZ = Path(__file__).resolve().parents[1]


# -- el oraculo: las funciones viejas, copiadas tal cual --------------------------------


def _vieja(df: pd.DataFrame, override: object, candidates: tuple[str, ...]) -> str | None:
    """La que estaba en 34 jobs (y como ``_pick`` en hats_job y launch_readiness_job)."""
    if override:
        return str(override) if str(override) in df.columns else None
    return next((c for c in candidates if c in df.columns), None)


def _vieja_con_alias(df, override, candidates, canonical=None):
    """La de ``abc_xyz_job.py`` / ``excess_obsolete_job.py`` hasta 2026-11-14."""
    if override:
        return str(override) if str(override) in df.columns else None
    directo = next((c for c in candidates if c in df.columns), None)
    if directo is not None or canonical is None:
        return directo
    from jobs.intake import ALIASES

    conocidas = {str(c).strip().lower(): str(c) for c in df.columns}
    for alias in ALIASES.get(canonical, ()):
        encontrada = conocidas.get(alias.strip().lower())
        if encontrada is not None:
            return encontrada
    return None


# -- estrategias -------------------------------------------------------------------------

_PALABRAS = st.sampled_from([
    "sku", "product", "id", "qty", "quantity", "date", "cost", "unit", "price", "on", "hand",
    "lead", "time", "days", "demand", "codigo", "stock", "descripcion", "y", "p", "r",
])
_SEPARADORES = st.sampled_from(["_", " ", "-", "", "."])


@st.composite
def _nombre(draw) -> str:
    partes = draw(st.lists(_PALABRAS, min_size=1, max_size=3))
    return draw(_SEPARADORES).join(partes)


@st.composite
def _cosmetica(draw, base: str) -> str:
    """Una variante del mismo encabezado: mayusculas, espacios, guiones, acentos."""
    texto = base
    if draw(st.booleans()):
        texto = texto.upper()
    if draw(st.booleans()):
        texto = texto.replace("_", draw(st.sampled_from([" ", "-", ""])))
    if draw(st.booleans()):
        texto = f"{' ' * draw(st.integers(0, 2))}{texto}{' ' * draw(st.integers(0, 2))}"
    if draw(st.booleans()):
        texto = texto.replace("o", "ó", 1).replace("e", "é", 1)
    return texto


_CANDIDATOS = st.lists(_nombre(), min_size=1, max_size=4, unique=True).map(tuple)
_ENCABEZADOS = st.lists(_nombre(), min_size=1, max_size=6, unique=True)


def _frame(encabezados) -> pd.DataFrame:
    return pd.DataFrame([[0] * len(encabezados)], columns=list(encabezados))


def _nueva(columns, override, candidates):
    try:
        return pick_column(columns, override, candidates)
    except ValueError as exc:
        return exc


# -- P1: superconjunto ---------------------------------------------------------------------


@given(encabezados=_ENCABEZADOS, candidatos=_CANDIDATOS)
def test_p1_lo_que_la_vieja_elegia_la_nueva_lo_elige_igual(encabezados, candidatos):
    df = _frame(encabezados)
    vieja = _vieja(df, None, candidatos)
    nueva = _nueva(df, None, candidatos)

    if vieja is not None:
        assert nueva == vieja
    elif isinstance(nueva, AmbiguousColumnError):
        assert all(normalize_header(h) == normalize_header(nueva.candidate) for h in nueva.headers)
    elif nueva is not None:
        assert any(
            normalize_header(nueva) == normalize_header(c) and len(normalize_header(c)) >= MIN_NORMALIZED_LEN
            for c in candidatos
        )


@given(encabezados=_ENCABEZADOS, candidatos=_CANDIDATOS)
def test_p1_el_envoltorio_con_alias_no_cambia_lo_que_resolvia(encabezados, candidatos):
    from jobs.abc_xyz_job import _pick_column as envoltorio

    df = _frame(encabezados)
    vieja = _vieja_con_alias(df, None, candidatos, "product_id")
    try:
        nueva = envoltorio(df, None, candidatos, "product_id")
    except ValueError as exc:
        nueva = exc

    if vieja is not None:
        assert nueva == vieja


@given(encabezados=_ENCABEZADOS, candidatos=_CANDIDATOS, data=st.data())
def test_p1_un_override_existente_gana_y_uno_inexistente_se_nombra(encabezados, candidatos, data):
    df = _frame(encabezados)
    existente = data.draw(st.sampled_from(encabezados))
    assert pick_column(df, existente, candidatos) == existente

    inexistente = "no_esta_en_el_archivo"
    assume(inexistente not in encabezados)
    with pytest.raises(ValueError, match=inexistente):
        pick_column(df, inexistente, candidatos)


# -- P2: cosmetica -------------------------------------------------------------------------


@given(base=_nombre(), otros=_ENCABEZADOS, data=st.data())
def test_p2_la_cosmetica_de_un_encabezado_no_cambia_la_columna_de_fondo(base, otros, data):
    assume(len(normalize_header(base)) >= MIN_NORMALIZED_LEN)
    ajenos = [o for o in otros if normalize_header(o) != normalize_header(base)]
    variante = data.draw(_cosmetica(base))
    assume(variante != base)

    elegida = pick_column([*ajenos, variante], None, (base,))

    assert elegida == variante


# -- P3: ambiguedad --------------------------------------------------------------------------


@given(base=_nombre(), data=st.data())
def test_p3_dos_encabezados_que_normalizan_igual_se_nombran_los_dos(base, data):
    assume(len(normalize_header(base)) >= MIN_NORMALIZED_LEN)
    uno = data.draw(_cosmetica(base))
    otro = data.draw(_cosmetica(base))
    assume(len({uno, otro, base}) == 3)

    with pytest.raises(AmbiguousColumnError) as exc:
        pick_column([uno, otro], None, (base,))

    assert set(exc.value.headers) == {uno, otro}
    assert repr(uno) in str(exc.value) and repr(otro) in str(exc.value)


def test_p3_un_exacto_gana_sobre_dos_que_solo_normalizan_igual():
    assert pick_column(["sku", "SKU", " Sku "], None, ("sku",)) == "sku"


# -- P4: el normalizador -------------------------------------------------------------------


@given(st.text())
def test_p4_normalizar_es_idempotente(texto):
    assert normalize_header(normalize_header(texto)) == normalize_header(texto)


@given(st.text(alphabet="abcxyzpr0123", min_size=1, max_size=2), st.sampled_from([".", "_", "(", "-", "#"]))
def test_p4_una_clave_corta_nunca_coincide_por_forma(texto, signo):
    """Una clave de una o dos letras no se compara sin su puntuacion: ``y`` no es ``Y.``
    (un anio) ni ``(y)`` (una nota). Si pliega mayusculas y espacios alrededor: ``X`` y
    `` x `` son ``x`` -- sin eso, las herramientas de coordenadas no aceptaban ``X``/``Y``."""
    assume(len(normalize_header(texto)) < MIN_NORMALIZED_LEN)

    assert pick_column([f"{texto}{signo}"], None, (texto,)) is None
    assert pick_column([f"{signo}{texto}"], None, (texto,)) is None
    assert pick_column([f"  {texto.upper()} "], None, (texto,)) == f"  {texto.upper()} "


def test_p4_el_acento_se_pliega_en_vez_de_borrarse():
    assert normalize_header("Descripción") == "descripcion"
    assert normalize_header("Código") == "codigo"


def test_p4_intake_reexporta_el_mismo_normalizador():
    from jobs import intake

    assert intake._norm is normalize_header


# -- P5: los candidatos reales del repo, mutados -------------------------------------------


def _tuplas_de_candidatos() -> list[tuple[str, ...]]:
    """Toda tupla de strings asignada a un nombre ``_*_COLS`` (o pasada literal a un
    ``_pick``/``_pick_column``) en ``jobs/``: los candidatos que un cliente encuentra hoy."""
    tuplas: set[tuple[str, ...]] = set()
    for ruta in sorted((RAIZ / "jobs").glob("*.py")):
        arbol = ast.parse(ruta.read_text(encoding="utf-8"))
        for nodo in ast.walk(arbol):
            valor = None
            if isinstance(nodo, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id.endswith("_COLS") for t in nodo.targets
            ):
                valor = nodo.value
            if isinstance(valor, ast.Tuple) and valor.elts and all(
                isinstance(e, ast.Constant) and isinstance(e.value, str) for e in valor.elts
            ):
                tuplas.add(tuple(e.value for e in valor.elts))
    return sorted(tuplas)


_TUPLAS_REALES = _tuplas_de_candidatos()
_MUTACIONES = {
    "mayusculas": str.upper,
    "titulo": lambda s: s.replace("_", " ").title(),
    "espacios": lambda s: f"  {s} ",
    "guiones": lambda s: s.replace("_", "-"),
    "acento": lambda s: unicodedata.normalize("NFC", s.replace("o", "ó", 1)),
}


def test_p5_el_repo_tiene_tuplas_de_candidatos_para_probar():
    """Control positivo: si la cosecha se vacia, P5 pasaria sin probar nada."""
    assert len(_TUPLAS_REALES) >= 40


@pytest.mark.parametrize("mutacion", sorted(_MUTACIONES))
def test_p5_cada_candidato_real_resiste_la_cosmetica(mutacion):
    fallas = []
    for candidatos in _TUPLAS_REALES:
        for candidato in candidatos:
            if len(normalize_header(candidato)) < MIN_NORMALIZED_LEN:
                continue
            variante = _MUTACIONES[mutacion](candidato)
            if variante == candidato:
                continue
            elegida = pick_column(["otra_columna", variante], None, candidatos)
            if elegida != variante:
                fallas.append((candidatos, candidato, variante, elegida))

    assert not fallas, fallas[:10]


# -- la guardia: la copia vieja no vuelve a jobs/ ------------------------------------------

#: Las funciones locales de "elegir columna" que quedan en ``jobs/``, con su razon. Antes
#: eran 43 en 8 implementaciones; ahora todo lo demas importa ``src.columns.pick_column``.
LOCALES_PERMITIDAS: dict[tuple[str, str], str] = {
    ("jobs/abc_xyz_job.py", "_pick_column"): (
        "envoltorio: prueba el vocabulario de jobs/intake.py ANTES de la forma, para no cambiar "
        "lo que ya resolvia; la forma va al final"
    ),
    ("jobs/excess_obsolete_job.py", "_pick_column"): "el mismo envoltorio que abc_xyz_job",
    ("jobs/scor_audit_job.py", "_pick_column"): "delega sin override: este job no recibe mapeo explicito",
    ("jobs/repricing_job.py", "_pick"): "delega sin override",
    ("jobs/flow_map_job.py", "_resolve_columns"): (
        "resuelve el mapeo entero con una tabla propia y ya normaliza con jobs.intake._norm"
    ),
    ("jobs/meli_presale_job.py", "_pick"): "elige el VALOR de una celda, no una columna",
}
_DELEGAN = (
    ("jobs/abc_xyz_job.py", "_pick_column"),
    ("jobs/excess_obsolete_job.py", "_pick_column"),
    ("jobs/scor_audit_job.py", "_pick_column"),
    ("jobs/repricing_job.py", "_pick"),
)
_CUERPO_VIEJO = ast.dump(ast.Module(body=ast.parse(
    "if override:\n"
    "    return str(override) if str(override) in df.columns else None\n"
    "return next((c for c in candidates if c in df.columns), None)\n"
).body, type_ignores=[]))


def _sin_docstring(funcion: ast.FunctionDef) -> list[ast.stmt]:
    cuerpo = list(funcion.body)
    if cuerpo and isinstance(cuerpo[0], ast.Expr) and isinstance(cuerpo[0].value, ast.Constant):
        cuerpo = cuerpo[1:]
    return cuerpo


def _funciones_de_jobs() -> dict[tuple[str, str], ast.FunctionDef]:
    funciones = {}
    for ruta in sorted((RAIZ / "jobs").glob("*.py")):
        for nodo in ast.walk(ast.parse(ruta.read_text(encoding="utf-8"))):
            if isinstance(nodo, ast.FunctionDef):
                funciones.setdefault((f"jobs/{ruta.name}", nodo.name), nodo)
    return funciones


def test_ninguna_copia_local_de_elegir_columna_vuelve_a_jobs():
    funciones = _funciones_de_jobs()
    locales = {k for k in funciones if k[1] in {"_pick_column", "_pick", "_resolve_columns"}}

    assert not sorted(locales - set(LOCALES_PERMITIDAS)), (
        "copia local nueva de 'elegir columna': importa src.columns.pick_column "
        f"(o declarala en LOCALES_PERMITIDAS con la razon): {sorted(locales - set(LOCALES_PERMITIDAS))}"
    )
    assert not sorted(set(LOCALES_PERMITIDAS) - locales), "entradas viejas en LOCALES_PERMITIDAS"


def test_el_cuerpo_viejo_no_reaparece_con_otro_nombre():
    con_el_cuerpo = sorted(
        k for k, f in _funciones_de_jobs().items()
        if ast.dump(ast.Module(body=_sin_docstring(f), type_ignores=[])) == _CUERPO_VIEJO
    )
    assert not con_el_cuerpo, f"la comparacion exacta volvio: {con_el_cuerpo}"


def test_los_envoltorios_delegan_en_la_regla():
    funciones = _funciones_de_jobs()
    for clave in _DELEGAN:
        llamadas = {
            n.func.id for n in ast.walk(funciones[clave])
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        }
        assert "pick_column" in llamadas, f"{clave} ya no delega en src.columns.pick_column"
