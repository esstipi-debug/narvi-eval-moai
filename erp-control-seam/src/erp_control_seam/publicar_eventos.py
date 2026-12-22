"""La Costura de compras publica su bandeja del muelle en el sobre comun (contrato ``event-envelope/1``).

Cada nodo de sitio guarda sus eventos en una bandeja de salida encadenada (``site_edge``, tabla
``site_outbox``). Este modulo la traduce renglon por renglon, en orden, al sobre comun: un flujo por
sitio, ``costura-de-compras/muelle-<sitio>``. Lo que pasa en el muelle es un ``record``; lo que el
servidor rechazo, un ``alert``. El texto publico del contrato vive en Mellon
(``contracts/event-envelope/``).

El sobre no lleva credenciales ni datos del camion: quien cuenta, descarta o devuelve va como rol y,
si hay clave, como sello; los ids de credencial y de dispositivo, la patente y las coordenadas que
trae la bandeja no salen.

La forma canonica es ``crypto.canonical_json_bytes``, la misma del contrato, con la regla que el
contrato agrega: ningun numero con coma. Cuando la Costura consuma el paquete comun ``narvi``, este
sellado pasa a ser el del nucleo comun (decision del 2026-11-21).
"""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .crypto import canonical_hash, canonical_json_bytes
from .wire import BlindCountPayload, SiteEventType, SiteToServerEnvelope

CONTRATO = "event-envelope/1"
GENESIS = "GENESIS"
PRODUCTOR = "costura-de-compras"
RECHAZADO = "REJECTED"
ETIQUETAS = {
    SiteEventType.GATE_ARRIVED: "Llegada a la puerta",
    SiteEventType.WEIGHED_IN: "Pesaje de entrada",
    SiteEventType.UNLOADING: "Descarga",
    SiteEventType.BLOCKED_103: "Recepcion en cuarentena (103)",
    SiteEventType.BLIND_COUNT: "Conteo ciego",
    SiteEventType.SCRAP: "Merma",
    SiteEventType.RETURN_124: "Devolucion al proveedor (124)",
    SiteEventType.DEPART: "Salida del camion",
}
# Quien firma cada evento del muelle con su credencial; el resto lo registra el nodo.
ROLES = {SiteEventType.BLIND_COUNT: "contador", SiteEventType.SCRAP: "operario", SiteEventType.RETURN_124: "inspector"}
_CREDENCIALES = ("counter_badge_id", "operator_badge_id", "inspector_badge_id")
_COLUMNAS = (
    "seq_no, event_id, delivery_id, prev_hash, event_hash, envelope_json, synced, server_outcome, server_reject_code"
)


# --- Sellado (la parte de quien publica) ------------------------------------------


def _sin_coma_flotante(valor: Any, ruta: str = "$") -> None:
    if isinstance(valor, float):
        raise ValueError(f"{ruta}: numero con coma flotante {valor!r}; va como entero o como texto")
    if isinstance(valor, Mapping):
        for clave, item in valor.items():
            _sin_coma_flotante(item, f"{ruta}.{clave}")
    elif isinstance(valor, (list, tuple)):
        for indice, item in enumerate(valor):
            _sin_coma_flotante(item, f"{ruta}[{indice}]")


def huella(valor: Any) -> str:
    """SHA-256 de la forma canonica del contrato."""
    _sin_coma_flotante(valor)
    return canonical_hash(valor)


def huella_sobre(sobre: Mapping[str, Any]) -> str:
    return huella({clave: valor for clave, valor in sobre.items() if clave != "hash"})


def sellar(evento: Mapping[str, Any], anterior: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """El evento como el sobre siguiente de su flujo: numerado, encadenado y con su huella."""
    sobre = {**evento, "contract": CONTRATO}
    if anterior is None:
        sobre["seq"], sobre["prev_hash"] = 1, GENESIS
    else:
        sobre["seq"], sobre["prev_hash"] = int(anterior["seq"]) + 1, anterior["hash"]
    if "payload" in sobre:
        sobre["payload_sha256"] = huella(sobre["payload"])
    sobre["hash"] = huella_sobre(sobre)
    return sobre


def verificar_cadena(sobres: Sequence[Mapping[str, Any]]) -> list[str]:
    """Numeracion 1, 2, 3..., huella del anterior y propia. La revision completa es la del contrato."""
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
    texto = "".join(canonical_json_bytes(sobre).decode("utf-8") + "\n" for sobre in sobres)
    Path(ruta).write_text(texto, encoding="utf-8", newline="\n")


def sello(credencial: str | None, clave: bytes | None) -> str | None:
    """HMAC-SHA256 de la credencial con una clave del productor; sin clave, nulo."""
    if not clave or not credencial:
        return None
    return hmac.new(clave, credencial.encode("utf-8"), hashlib.sha256).hexdigest()


def _utc(momento: datetime) -> str:
    fecha = (momento if momento.tzinfo else momento.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)
    fraccion = f".{fecha.microsecond:06d}" if fecha.microsecond else ""
    return f"{fecha.strftime('%Y-%m-%dT%H:%M:%S')}{fraccion}Z"


def _slug(texto: str) -> str:
    limpio = "".join(c if c.isascii() and c.isalnum() else "-" for c in texto.lower()).strip("-")
    return "-".join(parte for parte in limpio.split("-") if parte) or "sitio"


# --- La bandeja como flujo ----------------------------------------------------


def _datos_del_muelle(sobre_sitio: SiteToServerEnvelope) -> dict[str, Any]:
    """Lo que se puede publicar de la carga: cantidades y ubicacion, sin credenciales ni datos del camion."""
    carga = sobre_sitio.payload
    if isinstance(carga, BlindCountPayload):
        lineas = [
            {"sku": linea.sku, "unidad": linea.uom_code, "contado": linea.counted_decimal} for linea in carga.lines
        ]
        return {"ubicacion": carga.bin_location, "lineas": lineas}
    datos = {}
    for campo in ("sku", "uom_code", "units_decimal"):
        if hasattr(carga, campo):
            datos[campo] = str(getattr(carga, campo))
    return datos


def _credencial(sobre_sitio: SiteToServerEnvelope) -> str | None:
    return next((getattr(sobre_sitio.payload, c) for c in _CREDENCIALES if getattr(sobre_sitio.payload, c, None)), None)


def de_renglon(renglon: Sequence[Any], clave: bytes | None = None) -> dict[str, Any]:
    """Un renglon de ``site_outbox`` como evento listo para sellar."""
    seq_no, _event_id, delivery_id, _prev, event_hash, envelope_json, _synced, outcome, reject = renglon
    sobre_sitio = SiteToServerEnvelope.model_validate_json(envelope_json)
    tipo = sobre_sitio.event_type
    rechazado = outcome == RECHAZADO
    if tipo in ROLES:
        actor = {"type": "person", "role": ROLES[tipo], "seal": sello(_credencial(sobre_sitio), clave)}
    else:
        actor = {"type": "system", "role": "nodo-muelle", "seal": None}
    resumen = f"{ETIQUETAS[tipo]} de la entrega {delivery_id} (OC {sobre_sitio.po_number})"
    resumen += f": el servidor lo rechazo ({reject})." if rechazado else "."
    payload = {
        "sitio": sobre_sitio.site_id,
        "bandeja_seq": int(seq_no),
        "bandeja_hash": event_hash,
        "sin_enlace": sobre_sitio.offline_buffered,
        "servidor": outcome or "pendiente",
        **_datos_del_muelle(sobre_sitio),
    }
    if reject:
        payload["rechazo"] = reject
    momento = _utc(sobre_sitio.event_ts_utc)
    return {
        "producer": PRODUCTOR,
        "stream": f"muelle-{_slug(sobre_sitio.site_id)}",
        "event_id": f"bandeja:{sobre_sitio.site_id}:{seq_no}",
        "event_type": f"muelle.{tipo.value.lower()}",
        "kind": "alert" if rechazado else "record",
        "actor": actor,
        "objects": [{"type": "entrega", "id": delivery_id}, {"type": "orden-de-compra", "id": sobre_sitio.po_number}],
        "summary": resumen[:280],
        "occurred_at": momento,
        "recorded_at": momento,
        "payload": payload,
        "signature_ref": None,
    }


def publicar(conexion: sqlite3.Connection, *, clave_sello: bytes | None = None) -> list[dict[str, Any]]:
    """La bandeja del nodo, en orden, como un flujo del sobre comun."""
    renglones = conexion.execute(f"SELECT {_COLUMNAS} FROM site_outbox ORDER BY seq_no ASC").fetchall()  # noqa: S608
    sobres: list[dict[str, Any]] = []
    for renglon in renglones:
        sobres.append(sellar(de_renglon(renglon, clave_sello), sobres[-1] if sobres else None))
    return sobres
