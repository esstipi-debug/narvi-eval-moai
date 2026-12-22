"""Sobre de eventos, version 1: la parte de quien publica, para cualquier producto.

El contrato es publico y vive en Mellon (``contracts/event-envelope/``, MIT): cada producto guarda
su memoria y publica sus eventos en el mismo sobre, y quien lee cruza lo que trae cada uno sin
compartir bases de datos. Aca no se importa Mellon: el nucleo implementa el contrato por su cuenta,
y ``tests/test_sobre.py`` fija la huella del ejemplo publicado para que las dos implementaciones no
se separen.

Un flujo es una cadena: sobres numerados 1, 2, 3..., cada uno con la huella del anterior (el
primero, ``GENESIS``). La huella es SHA-256 del JSON canonico: claves ordenadas, sin espacios,
UTF-8 y sin numeros con coma flotante. Un sobre nunca lleva el nombre de una persona: lleva su rol
y, si el productor tiene clave, un sello que no deja ver quien es.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CONTRATO = "event-envelope/1"
GENESIS = "GENESIS"
CLASES = ("record", "alert", "proposal", "signature", "execution", "undo")
# Una firma dice que una persona nombrada aprobo o rechazo; una ejecucion o un deshecho, que cambio
# un sistema de registro. Las tres apuntan (``signature_ref``) a la aprobacion que las permitio.
CLASES_FIRMADAS = ("signature", "execution", "undo")


def canonico(valor: Any) -> bytes:
    """JSON canonico: claves ordenadas, sin espacios, UTF-8 y sin numeros con coma flotante."""
    _sin_coma_flotante(valor, "$")
    return json.dumps(valor, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sin_coma_flotante(valor: Any, ruta: str) -> None:
    if isinstance(valor, float):
        raise ValueError(f"{ruta}: numero con coma flotante {valor!r}; va como entero o como texto")
    if isinstance(valor, Mapping):
        for clave, item in valor.items():
            _sin_coma_flotante(item, f"{ruta}.{clave}")
    elif isinstance(valor, (list, tuple)):
        for indice, item in enumerate(valor):
            _sin_coma_flotante(item, f"{ruta}[{indice}]")


def huella_payload(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonico(payload)).hexdigest()


def huella_sobre(sobre: Mapping[str, Any]) -> str:
    """SHA-256 del sobre canonico, sin su propio campo ``hash``."""
    return hashlib.sha256(canonico({clave: valor for clave, valor in sobre.items() if clave != "hash"})).hexdigest()


def sellar(evento: Mapping[str, Any], anterior: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """El evento como el sobre siguiente de su flujo: numerado, encadenado y con su huella.

    ``evento`` trae todos los campos menos ``contract``, ``seq``, ``prev_hash`` y ``hash`` (y menos
    ``payload_sha256`` cuando trae ``payload``). ``anterior`` es el ultimo sobre del mismo flujo, o
    None para el primero.
    """
    sobre = {**evento, "contract": CONTRATO}
    if anterior is None:
        sobre["seq"], sobre["prev_hash"] = 1, GENESIS
    else:
        sobre["seq"], sobre["prev_hash"] = int(anterior["seq"]) + 1, anterior["hash"]
    if "payload" in sobre:
        sobre["payload_sha256"] = huella_payload(sobre["payload"])
    sobre["hash"] = huella_sobre(sobre)
    return sobre


def sellar_flujo(eventos: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Los eventos, en el orden dado, como un flujo nuevo que empieza en ``GENESIS``."""
    sobres: list[dict[str, Any]] = []
    for evento in eventos:
        sobres.append(sellar(evento, sobres[-1] if sobres else None))
    return sobres


def verificar_cadena(sobres: Sequence[Mapping[str, Any]]) -> list[str]:
    """La cadena del flujo: numeracion 1, 2, 3..., la huella del anterior y la propia.

    La revision completa del sobre (campos, listas cerradas, personas) es la del verificador de
    referencia del contrato; esta es la que el nucleo necesita para no publicar una cadena rota.
    """
    errores = []
    for indice, sobre in enumerate(sobres, start=1):
        previa = GENESIS if indice == 1 else sobres[indice - 2].get("hash")
        if sobre.get("seq") != indice:
            errores.append(f"sobre {indice}: seq {sobre.get('seq')!r}, se esperaba {indice}")
        if sobre.get("prev_hash") != previa:
            errores.append(f"sobre {indice}: prev_hash no es la huella del sobre {indice - 1}")
        if sobre.get("hash") != huella_sobre(sobre):
            errores.append(f"sobre {indice}: la huella no coincide con el contenido")
    return errores


def escribir_jsonl(ruta: str | Path, sobres: Iterable[Mapping[str, Any]]) -> None:
    """Un sobre por linea, en forma canonica."""
    texto = "".join(canonico(sobre).decode("utf-8") + "\n" for sobre in sobres)
    Path(ruta).write_text(texto, encoding="utf-8", newline="\n")


def a_utc(momento: datetime | float | int) -> str:
    """Un momento en UTC, RFC 3339 con ``Z``. Un ``datetime`` sin zona se lee como UTC."""
    if isinstance(momento, datetime):
        fecha = momento if momento.tzinfo else momento.replace(tzinfo=timezone.utc)
    else:
        fecha = datetime.fromtimestamp(float(momento), tz=timezone.utc)
    fecha = fecha.astimezone(timezone.utc)
    fraccion = f".{fecha.microsecond:06d}" if fecha.microsecond else ""
    return f"{fecha.strftime('%Y-%m-%dT%H:%M:%S')}{fraccion}Z"


def sin_coma_flotante(valor: Any) -> Any:
    """El mismo dato, apto para el sobre: un numero con coma pasa a texto, y lo que no es JSON, tambien."""
    if valor is None or isinstance(valor, (bool, int, str)):
        return valor
    if isinstance(valor, float):
        return repr(valor) if math.isfinite(valor) else str(valor)
    if isinstance(valor, Mapping):
        return {str(clave): sin_coma_flotante(item) for clave, item in valor.items()}
    if isinstance(valor, (list, tuple)):
        return [sin_coma_flotante(item) for item in valor]
    if isinstance(valor, datetime):
        return a_utc(valor)
    return str(valor)


def sello(credencial: str | None, clave: bytes | None) -> str | None:
    """El sello de una persona: HMAC-SHA256 de su credencial con una clave del productor.

    Sin clave o sin credencial, nulo. El sobre nunca lleva la credencial ni el nombre.
    """
    if not clave or not credencial:
        return None
    return hmac.new(clave, credencial.encode("utf-8"), hashlib.sha256).hexdigest()
