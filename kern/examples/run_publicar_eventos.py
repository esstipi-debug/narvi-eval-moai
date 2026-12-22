"""Kern publica una corrida de muestra en el sobre comun, con las tres fuentes y sus APIs reales.

OFFLINE y con tiempo fijo. Arma en una carpeta temporal un ledger de eventos, una cola de autonomia y
una bitacora de escrituras, con una historia corta:

1. dos monitores avisan: SKU-104 cruzo su punto de pedido y el exceso de SKU-311 crece;
2. revisar el exceso de SKU-311 corre solo (T1), bajo la autorizacion permanente de su ruta;
3. reponer SKU-104 espera firma (T2); una revisora la firma y la escritura se aplica;
4. bajar el punto de pedido de SKU-207 espera firma y se veta;
5. el plazo del proveedor de SKU-415 se corrio, y se escala a una persona (T3);
6. la escritura firmada de SKU-104 se deshace.

Despues publica el flujo ``kern/operacion``. La revisora tiene nombre en las fuentes, como en la
demo de la capa habilitante; en el flujo no aparece: va su rol y, con ``LINCHPIN_EVENT_SEAL_KEY``,
su sello.

Usage:
    python examples/run_publicar_eventos.py --salida kern-demo.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nosilo_core.writeback_store import TIPO_APLICADO, TIPO_DESHECHO, AppendOnlyJournal
from scm_agent.autonomy import (
    STATUS_APPLIED,
    STATUS_APPLYING,
    STATUS_AUTO_EXECUTED,
    STATUS_ESCALATED,
    STATUS_PENDING,
    STATUS_REJECTED,
    AutonomyLedger,
)
from scm_agent.events import Event, EventLedger
from scm_agent.publicar_eventos import FLUJO, PRODUCTOR, clave_del_entorno, guardar, publicar

T0 = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
REVISORA = "Revisora de muestra"


def _en(minutos: int) -> datetime:
    return T0 + timedelta(minutes=minutos)


def _avisos(ledger: EventLedger) -> None:
    ledger.emit(
        Event(
            type="rop_breach",
            severity="high",
            source="monitor.inventario",
            dedup_key="rop:SKU-104",
            sku="SKU-104",
            payload={"posicion": 12.0, "punto_de_pedido": 40.0},
            ts=_en(0),
        )
    )
    ledger.emit(
        Event(
            type="excess_growing",
            severity="medium",
            source="monitor.inventario",
            dedup_key="exceso:SKU-311",
            sku="SKU-311",
            payload={"dias_de_inventario": 96.5},
            ts=_en(1),
        )
    )


def _cola(cola: AutonomyLedger) -> None:
    cola.record(
        tier="T1",
        status=STATUS_AUTO_EXECUTED,
        event_type="excess_growing",
        event_id="exceso:SKU-311",
        summary="Revisar el exceso de SKU-311: dentro de su banda, corre solo.",
        sku="SKU-311",
        tool="excess_obsolete",
        now=_en(2),
    )
    reponer = cola.record(
        tier="T2",
        status=STATUS_PENDING,
        event_type="rop_breach",
        event_id="rop:SKU-104",
        summary="Reponer 60 unidades de SKU-104: espera firma.",
        sku="SKU-104",
        tool="inventory_optimization",
        now=_en(3),
        ttl_seconds=3600,
    )
    cola.claim_for_apply(reponer.id)
    cola.resolve(reponer.id, STATUS_APPLIED, REVISORA, payload={"unidades": 60}, now=_en(18), expected=STATUS_APPLYING)
    bajar = cola.record(
        tier="T2",
        status=STATUS_PENDING,
        event_type="rop_breach",
        event_id="rop:SKU-207",
        summary="Bajar el punto de pedido de SKU-207 de 80 a 55: espera firma.",
        sku="SKU-207",
        tool="inventory_optimization",
        now=_en(4),
        ttl_seconds=3600,
    )
    cola.resolve(bajar.id, STATUS_REJECTED, REVISORA, payload={"motivo": "el proveedor cambia el plazo"}, now=_en(22))
    cola.record(
        tier="T3",
        status=STATUS_ESCALATED,
        event_type="lead_time_drift",
        event_id="plazo:SKU-415",
        summary="El plazo del proveedor de SKU-415 se corrio: decide una persona.",
        sku="SKU-415",
        now=_en(25),
    )


def _escrituras(bitacora: AppendOnlyJournal) -> None:
    contenido = hashlib.sha256(b"SKU-104 punto_de_pedido 40 -> 60").hexdigest()
    bitacora.append(
        TIPO_APLICADO,
        "sku-104-reponer-1",
        target="SKU-104/punto_de_pedido",
        actor=REVISORA,
        content_hash=contenido,
        at=_en(19).timestamp(),
    )
    bitacora.append(
        TIPO_DESHECHO,
        "sku-104-reponer-1",
        target="SKU-104/punto_de_pedido",
        actor=REVISORA,
        content_hash=contenido,
        at=_en(40).timestamp(),
    )


def run(salida: str | Path) -> list[dict]:
    """Arma las tres fuentes, publica el flujo en ``salida`` y lo devuelve. ``ValueError`` si la cadena no cierra."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as carpeta:
        base = Path(carpeta)
        eventos = EventLedger(base / "eventos.sqlite3")
        _avisos(eventos)
        cola = AutonomyLedger(base / "autonomia.sqlite3")
        _cola(cola)
        bitacora = AppendOnlyJournal(base / "escrituras.sqlite3")
        _escrituras(bitacora)
        sobres = publicar(
            eventos=eventos.list_all(),
            registros=cola.list_all(),
            escrituras=bitacora.events(),
            clave_sello=clave_del_entorno(),
        )
        cola.close()
        bitacora.close()
        del eventos
    errores = guardar(sobres, salida)
    if errores:
        raise ValueError("; ".join(errores))
    return sobres


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Corrida de muestra: Kern publica sus eventos en el sobre comun.")
    parser.add_argument("--salida", required=True, help="archivo JSON Lines del flujo")
    args = parser.parse_args(argv)
    sobres = run(args.salida)
    clases: dict[str, int] = {}
    for sobre in sobres:
        clases[sobre["kind"]] = clases.get(sobre["kind"], 0) + 1
    detalle = ", ".join(f"{clase} {n}" for clase, n in sorted(clases.items()))
    print(f"OK: {len(sobres)} sobres de {PRODUCTOR}/{FLUJO} en {args.salida} ({detalle})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
