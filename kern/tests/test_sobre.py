"""El sobre de eventos del nucleo implementa el mismo contrato que el ejemplo publicado en Mellon."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from nosilo_core import sobre

# El primer sobre de mellon/contracts/event-envelope/examples/valid-stream.jsonl, campo por campo, y la
# huella que publica el README del contrato. Kern no importa Mellon: si una de las dos implementaciones
# cambia la forma canonica, esta prueba se pone roja.
FOTO = "9b2e7c4a1f6d3b8e5c0a7f2d9b4e1c6a3f8d5b0e7c2a9f4d1b6e3c8a5f0d7b2e"
EJEMPLO_DE_MELLON = {
    "producer": "example-dock",
    "stream": "receiving",
    "event_id": "rcv-0001",
    "event_type": "blind_count.recorded",
    "kind": "record",
    "actor": {"type": "system", "role": "rf-scanner", "seal": None},
    "objects": [{"type": "delivery", "id": "DLV-2207"}, {"type": "bin", "id": "A-01-03"}],
    "summary": "Blind count of 48 units at bin A-01-03 for delivery DLV-2207.",
    "occurred_at": "2026-11-22T13:05:00Z",
    "recorded_at": "2026-11-22T13:05:01Z",
    "payload": {"counted_units": 48, "unit": "each"},
    "attachments": [{"type": "photo", "sha256": FOTO}],
    "signature_ref": None,
}
HUELLA_DE_MELLON = "c0642e4b2aeca42074222d2744e8324c9b005419755a14613518e852577f492b"


def _evento(n: int) -> dict:
    return {**EJEMPLO_DE_MELLON, "event_id": f"e-{n}"}


def test_la_huella_es_la_del_contrato_publicado():
    sellado = sobre.sellar(EJEMPLO_DE_MELLON)
    assert sellado["hash"] == HUELLA_DE_MELLON
    assert (sellado["seq"], sellado["prev_hash"], sellado["contract"]) == (1, sobre.GENESIS, "event-envelope/1")


def test_un_flujo_sellado_es_una_cadena_y_cualquier_edicion_la_rompe():
    flujo = sobre.sellar_flujo(_evento(n) for n in range(3))
    assert sobre.verificar_cadena(flujo) == []
    assert [s["seq"] for s in flujo] == [1, 2, 3]
    assert flujo[1]["prev_hash"] == flujo[0]["hash"]
    editado = [flujo[0], {**flujo[1], "summary": "Otro."}, flujo[2]]
    assert sobre.verificar_cadena(editado) == ["sobre 2: la huella no coincide con el contenido"]
    assert "sobre 2: seq 3, se esperaba 2" in sobre.verificar_cadena([flujo[0], flujo[2]])


def test_ningun_numero_con_coma_entra_a_una_huella():
    with pytest.raises(ValueError, match="coma flotante"):
        sobre.canonico({"peso": 12.5})
    momento = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
    datos = {"peso": 12.5, "lista": [1.0, 2], "nan": float("nan"), "cuando": momento, "otro": object}
    limpio = sobre.sin_coma_flotante(datos)
    assert limpio["peso"] == "12.5"
    assert limpio["lista"] == ["1.0", 2]
    assert (limpio["nan"], limpio["cuando"]) == ("nan", "2026-11-22T12:00:00Z")
    sobre.canonico(limpio)


def test_los_momentos_van_en_utc_con_z():
    santiago = timezone(timedelta(hours=-3))
    assert sobre.a_utc(datetime(2026, 11, 22, 9, 5, tzinfo=santiago)) == "2026-11-22T12:05:00Z"
    assert sobre.a_utc(datetime(2026, 11, 22, 12, 5)) == "2026-11-22T12:05:00Z"
    assert sobre.a_utc(0) == "1970-01-01T00:00:00Z"
    assert sobre.a_utc(datetime(2026, 11, 22, 12, 5, 0, 250, tzinfo=timezone.utc)) == "2026-11-22T12:05:00.000250Z"


def test_el_sello_no_deja_ver_la_credencial():
    assert sobre.sello("Ana Revisora", None) is None
    assert sobre.sello(None, b"clave") is None
    sellado = sobre.sello("Ana Revisora", b"clave")
    assert len(sellado) == 64 and set(sellado) <= set("0123456789abcdef")
    assert sellado == sobre.sello("Ana Revisora", b"clave")
    assert sellado != sobre.sello("Otra Persona", b"clave")
    assert sellado != sobre.sello("Ana Revisora", b"otra clave")


def test_el_archivo_es_un_sobre_canonico_por_linea(tmp_path):
    flujo = sobre.sellar_flujo(_evento(n) for n in range(2))
    ruta = tmp_path / "flujo.jsonl"
    sobre.escribir_jsonl(ruta, flujo)
    lineas = ruta.read_text(encoding="utf-8").splitlines()
    assert lineas == [sobre.canonico(s).decode("utf-8") for s in flujo]
    assert [json.loads(linea) for linea in lineas] == flujo
