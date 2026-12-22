"""El catalogo de intenciones de decision del cockpit, y la lectura de una frase contra el.

Orquestacion flexible arriba (plan ``specs/004-preflight``): que vista arma el paso 3 lo decide
un archivo de datos, ``config/decision_intents.yaml``, no el codigo. Una intencion nombra los
bloques que ya existen; ningun bloque calcula nada propio. Si algun dia entra un modelo, solo
puede elegir una fila de este catalogo.

La lectura de una frase es por reglas, sin modelo (decision D3 del 2026-11-10: bandeja primero,
chat solo como entrada): palabra completa, sin tildes ni mayusculas, con el plural simple. Una
frase que no coincide con nada, o que empata, NO elige: devuelve hasta tres candidatas y el
motivo. Una vista por defecto ante una frase ambigua seria adivinar.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml

RUTA_CATALOGO = Path(__file__).resolve().parents[1] / "config" / "decision_intents.yaml"
#: Los bloques que la pagina sabe dibujar. Una intencion que nombra otro falla al cargar.
BLOQUES = ("preflight", "tarjeta_compra", "bandeja_t2", "enlace")
VERSION = 1
MAX_CANDIDATAS = 3
_ID = re.compile(r"^[a-z][a-z0-9_]*$")


@dataclass(frozen=True)
class Intencion:
    """Una decision que el comprador quiere tomar y los bloques que arman su vista."""

    id: str
    pregunta: str
    palabras: tuple[str, ...]
    bloques: tuple[str, ...]
    enlace: str | None = None
    calculadora: str | None = None


@dataclass(frozen=True)
class Coincidencia:
    """La intencion elegida, o ``None``, con las candidatas y por que no se eligio."""

    elegida: Intencion | None
    candidatas: tuple[Intencion, ...]
    motivo: str = ""


def _plegar(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("ascii")
    return sin_tildes.casefold()


def _palabras(texto: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", _plegar(texto)))


def _texto(entrada: dict, campo: str, donde: str) -> str:
    valor = entrada.get(campo)
    if not isinstance(valor, str) or not valor.strip():
        raise ValueError(f"{donde}: falta {campo!r}")
    return valor.strip()


def _lista(entrada: dict, campo: str, donde: str) -> tuple[str, ...]:
    valor = entrada.get(campo)
    if not isinstance(valor, list) or not valor or not all(isinstance(v, str) and v.strip() for v in valor):
        raise ValueError(f"{donde}: {campo!r} tiene que ser una lista no vacia de textos (sin {campo}, no hay bloque)"
                         if campo == "bloques" else f"{donde}: {campo!r} tiene que ser una lista no vacia de textos")
    return tuple(v.strip() for v in valor)


def _intencion(entrada: object, n: int) -> Intencion:
    if not isinstance(entrada, dict):
        raise ValueError(f"intencion {n}: tiene que ser un objeto")
    donde = f"intencion {entrada.get('id', n)!r}"
    ident = _texto(entrada, "id", donde)
    if not _ID.match(ident):
        raise ValueError(f"{donde}: el id va en minusculas, digitos y guion bajo")
    palabras = _lista(entrada, "palabras", donde)
    if any(len(_palabras(p)) != 1 for p in palabras):
        raise ValueError(f"{donde}: cada palabra va sola, sin espacios ni signos: {list(palabras)}")
    bloques = _lista(entrada, "bloques", donde)
    desconocidos = sorted(set(bloques) - set(BLOQUES))
    if desconocidos:
        raise ValueError(f"{donde}: bloque desconocido {desconocidos}; los que existen: {list(BLOQUES)}")
    enlace = entrada.get("enlace")
    if "enlace" in bloques and not (isinstance(enlace, str) and enlace.startswith("/")):
        raise ValueError(f"{donde}: el bloque 'enlace' pide un enlace que empiece con '/'")
    return Intencion(id=ident, pregunta=_texto(entrada, "pregunta", donde), palabras=palabras, bloques=bloques,
                     enlace=enlace, calculadora=entrada.get("calculadora"))


def cargar_catalogo(ruta: str | Path | None = None) -> tuple[Intencion, ...]:
    """Lee y valida el catalogo. Cualquier defecto levanta ``ValueError``: falla cerrada."""
    try:
        datos = yaml.safe_load(Path(ruta or RUTA_CATALOGO).read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"el catalogo de intenciones no es YAML valido: {exc}") from exc
    if not isinstance(datos, dict) or datos.get("version") != VERSION:
        raise ValueError(f"el catalogo de intenciones tiene que declarar version: {VERSION}")
    entradas = datos.get("intenciones")
    if not isinstance(entradas, list) or not entradas:
        raise ValueError("el catalogo no trae intenciones")
    catalogo = tuple(_intencion(entrada, n) for n, entrada in enumerate(entradas, start=1))
    vistos: set[str] = set()
    for intencion in catalogo:
        if intencion.id in vistos:
            raise ValueError(f"id repetido en el catalogo: {intencion.id!r}")
        vistos.add(intencion.id)
    return catalogo


def _coincide(palabra: str, tokens: set[str]) -> bool:
    clave = _plegar(palabra)
    return bool({clave, clave + "s", clave + "es"} & tokens)


def match_intent(texto: str, catalogo: Sequence[Intencion]) -> Coincidencia:
    """La intencion de la frase, por cuantas de sus palabras aparecen. Empate o nada: no elige."""
    tokens = _palabras(texto)
    puntaje = [(sum(1 for p in i.palabras if _coincide(p, tokens)), i) for i in catalogo]
    con_algo = sorted(((n, i) for n, i in puntaje if n > 0), key=lambda par: (-par[0], par[1].id))
    candidatas = tuple(i for _n, i in con_algo[:MAX_CANDIDATAS])
    if not con_algo:
        return Coincidencia(None, (), "ninguna intención coincide con la frase: elegí una de la lista")
    if len(con_algo) > 1 and con_algo[0][0] == con_algo[1][0]:
        return Coincidencia(None, candidatas, "empate entre intenciones: elegí una de las candidatas")
    return Coincidencia(con_algo[0][1], candidatas)
