"""Read a client CSV without assuming UTF-8 or a comma separator.

A Chilean export saved from Excel is typically ``;``-separated Windows-1252 --
Excel's "CSV UTF-8" option is opt-in and rarely the default a client actually
clicks. ``pd.read_csv`` assumes UTF-8 and a comma; on a real export it raises a
raw ``UnicodeDecodeError`` or ``ParserError`` straight through to whoever is
watching, which in ``webapp/app.py``'s public upload endpoints is an HTTP client
staring at a Python traceback fragment instead of their data.

Delimiter sniffing is safe to do on a Latin-1 decode of the raw bytes regardless
of the file's real encoding: the candidate delimiters are all ASCII, and every
single-byte encoding this module tries maps the ASCII range identically.
"""
from __future__ import annotations

import csv
from pathlib import Path

import pandas as pd

_ENCODINGS = ("utf-8-sig", "cp1252", "latin-1")
_DELIMITERS = (",", ";", "\t", "|")


def _sniff_delimiter(sample: str) -> str:
    try:
        return csv.Sniffer().sniff(sample, delimiters="".join(_DELIMITERS)).delimiter
    except csv.Error:
        return max(_DELIMITERS, key=sample.count)


def read_csv_robust(path: str | Path, *, sep: str | None = None, **kwargs) -> pd.DataFrame:
    """``pd.read_csv``, trying UTF-8 then cp1252 then Latin-1, with the delimiter
    sniffed unless ``sep`` is given explicitly.

    Raises the last ``UnicodeDecodeError`` if no encoding decodes the file, and
    lets any other pandas error (malformed CSV, no columns) propagate as-is --
    this only widens what counts as readable, it does not hide real failures.
    """
    path = Path(path)
    if sep is None:
        sample = path.read_bytes()[:8192].decode("latin-1")
        sep = _sniff_delimiter(sample)
    last_error: UnicodeDecodeError | None = None
    for encoding in _ENCODINGS:
        try:
            return pd.read_csv(path, encoding=encoding, sep=sep, **kwargs)
        except UnicodeDecodeError as exc:
            last_error = exc
            continue
    raise last_error


#: Los separadores que un export de planilla usa en vez de la coma, con su nombre.
_FOREIGN_SEPARATORS = {";": "semicolon (;)", "\t": "tab", "|": "pipe (|)"}
#: UTF-8 primero, exactamente como pandas: un archivo que hoy se lee, se lee igual.
_CLIENT_ENCODINGS = ("utf-8", "cp1252", "latin-1")


class ForeignSeparatorError(ValueError):
    """El archivo esta separado por otra cosa que comas. Es un ``ValueError`` a proposito:
    los ``_<x>_prepare`` lo traducen a ``needs_data`` con este mensaje."""


def read_client_csv(path: str | Path, **kwargs) -> pd.DataFrame:
    """``pd.read_csv`` para el archivo de un cliente, sin adivinar el separador.

    Dos diferencias con ``pd.read_csv``, y ninguna mas (``tests/test_csv_io.py``, P6):

    1. **Codificacion**: si no es UTF-8, prueba Windows-1252 y Latin-1 en vez de devolver
       el error crudo (``'utf-8' codec can't decode byte 0xf3``) como mensaje al cliente.
       Decodificar no cambia ningun numero.
    2. **Separador**: un archivo que pandas lee como UNA columna cuyo encabezado trae ``;``,
       tabulador o ``|`` se RECHAZA nombrando el separador. No se acepta a proposito: ese
       export casi siempre trae coma decimal y punto de miles -- ``1.234`` se leeria 1,234 y
       ``12,5`` quedaria como texto --, y aceptarlo sin leer los numeros en ese formato
       convierte un rechazo claro en un error silencioso de mil veces. Leerlo bien es un
       trabajo propio (pendiente P-10 del plan ``003-frontera-determinista``). Quien pasa
       ``sep``/``delimiter`` a mano no recibe este control: sabe que separador tiene.
    """
    ultimo: UnicodeDecodeError | None = None
    for encoding in _CLIENT_ENCODINGS:
        try:
            frame = pd.read_csv(path, encoding=encoding, **kwargs)
            break
        except UnicodeDecodeError as exc:
            ultimo = exc
    else:  # pragma: no cover - latin-1 decodifica cualquier byte
        raise ultimo
    if "sep" not in kwargs and "delimiter" not in kwargs and frame.shape[1] == 1:
        encabezado = str(frame.columns[0])
        for separador, nombre in _FOREIGN_SEPARATORS.items():
            if separador in encabezado:
                raise ForeignSeparatorError(
                    f"this file is separated by {nombre}, not commas: Kern reads "
                    "comma-separated CSV. Export it again choosing comma as the separator "
                    "(in Excel: Save As > CSV UTF-8, comma delimited), or upload the .xlsx. "
                    "A semicolon file usually also writes decimals with a comma, which Kern "
                    "will not guess at."
                )
    return frame
