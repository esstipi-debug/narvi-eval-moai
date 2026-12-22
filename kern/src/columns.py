"""Una sola forma de encontrar una columna en el archivo de un cliente.

El defecto (plan ``specs/003-frontera-determinista/plan.md``, PR-1a): 43 funciones en
``jobs/`` elegian la columna de un campo, en 8 implementaciones, y 36 eran identicas: el
``override`` del llamador, o el primer candidato que coincidiera **exacto, con mayusculas y
todo**. Con los encabezados en MAYUSCULAS, 26 de 29 herramientas rechazaban su propio
archivo valido; con espacios alrededor, 28 de 29. Mientras tanto el diagnostico
(``src/intake_scan.py``, que normaliza) le decia "verde" al cliente sobre ese mismo archivo,
y ``webapp/mcp_server.py`` prometia "matched flexibly (case/spacing-tolerant)".

La regla, en este orden:

1. **``override`` dado**: ese nombre exacto, o ``ValueError`` que lo nombra. Antes devolvia
   ``None`` y, si la columna era opcional, el mapeo explicito se perdia callado.
2. **un candidato exacto**, en el orden de la tupla, igual que antes. Todo archivo que hoy
   resuelve, resuelve a la MISMA columna: lo nuevo solo actua donde la respuesta era
   "no encontrada".
3. **solo si 2 no encontro**, cada candidato en orden contra los encabezados de texto:
   por forma (:func:`normalize_header`: mayusculas, espacios, guiones, acentos) si su forma
   tiene :data:`MIN_NORMALIZED_LEN` caracteres o mas; si es mas corta (``x``, ``y``, ``R``),
   solo por mayusculas y espacios alrededor -- sacarle puntuacion a una clave de una letra
   inventaria coincidencias (``Y.`` de un anio, ``(p)`` de una nota). Un encabezado
   coincide: ese. Dos: :class:`AmbiguousColumnError`, que los nombra; antes cualquiera de
   los dos podia ganar en silencio.

Solo libreria estandar, y en ``src/``: ``src/data_quality.py`` tenia su propia copia del
normalizador y no puede importar hacia arriba.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence

#: Una clave cuya forma normalizada es mas corta que esto solo pliega mayusculas y espacios.
MIN_NORMALIZED_LEN = 3

#: Cuantos encabezados se citan en un mensaje: un export ancho tiene cientos.
_HEADERS_IN_MESSAGE = 12


class AmbiguousColumnError(ValueError):
    """Dos encabezados del archivo son el mismo candidato una vez plegados."""

    def __init__(self, candidate: str, headers: Sequence[object]) -> None:
        self.candidate = candidate
        self.headers = tuple(headers)
        nombres = ", ".join(repr(h) for h in self.headers)
        super().__init__(
            f"columns {nombres} all read as {candidate!r} once case, spaces and accents are "
            "ignored; rename one of them, or name the right one explicitly"
        )


def normalize_header(value: object) -> str:
    """Header -> comparison key: acentos plegados, todo lo demas fuera.

    El plegado NFKD importa porque sin el ``[^a-z0-9]`` **borra** la vocal acentuada en vez
    de reducirla: ``Descripcion`` con tilde caia en ``descripcin``, que no coincide con
    ningun alias, y una cabecera ``Codigo`` con tilde caia en ``cdigo``. Un export de
    Defontana, Softland o Contpaqi no mapeaba esa columna y el job la trataba como ausente
    -- en un producto cuyo primer mercado es LatAm, ese era el modo de falla por defecto, no
    un caso borde. Con el plegado, ``Descripcion`` acentuada y ``descripcion`` son la misma
    clave.
    """
    folded = unicodedata.normalize("NFKD", str(value).lower())
    return re.sub(r"[^a-z0-9]", "", folded)


def _columns(frame_or_columns: object) -> list[object]:
    columns = getattr(frame_or_columns, "columns", frame_or_columns)
    return list(columns) if isinstance(columns, Iterable) else []


def _shown(columns: Sequence[object]) -> str:
    mostradas = ", ".join(repr(c) for c in columns[:_HEADERS_IN_MESSAGE])
    resto = len(columns) - _HEADERS_IN_MESSAGE
    return mostradas + (f" (+{resto} more)" if resto > 0 else "")


def _same_field(header: str, candidate: str) -> bool:
    """El paso 3 de la regla para un par: por forma, o -- clave corta -- por mayusculas."""
    clave = normalize_header(candidate)
    if len(clave) >= MIN_NORMALIZED_LEN:
        return normalize_header(header) == clave
    plano = candidate.strip().casefold()
    return bool(plano) and header.strip().casefold() == plano


def _by_form(columns: Sequence[object], candidates: Sequence[str]) -> str | None:
    texto = [c for c in columns if isinstance(c, str)]
    for candidate in candidates:
        coinciden = [c for c in texto if _same_field(c, candidate)]
        if len(coinciden) > 1:
            raise AmbiguousColumnError(candidate, coinciden)
        if coinciden:
            return coinciden[0]
    return None


def pick_column(
    frame_or_columns: object, override: object, candidates: Sequence[str],
) -> str | None:
    """La columna del archivo para un campo, o ``None`` si no esta. La regla, arriba.

    ``frame_or_columns`` es un ``DataFrame`` o cualquier iterable de encabezados.
    """
    columns = _columns(frame_or_columns)
    if override:
        name = str(override)
        if name in columns:
            return name
        raise ValueError(f"{name!r} is not a column of this file; columns are {_shown(columns)}")
    exacto = next((c for c in candidates if c in columns), None)
    return exacto if exacto is not None else _by_form(columns, candidates)
