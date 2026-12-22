"""La Costura publica su bandeja del muelle en el sobre comun: en orden, encadenada y sin credenciales."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from stack import T0, Stack, close_stack, make_stack, ordered_po, site_receive

from erp_control_seam import publicar_eventos as pub

# El primer sobre del ejemplo publicado en Mellon (contracts/event-envelope/examples/valid-stream.jsonl)
# y la huella que publica su README: las implementaciones del contrato tienen que dar el mismo numero.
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


@pytest.fixture
def s(tmp_path):
    stack = make_stack(tmp_path)
    yield stack
    close_stack(stack)


def _recibir(s: Stack) -> list[dict]:
    ordered_po(s, "PO-E1", (("SKU-1", "10", 1000),))
    site_receive(s, "PO-E1", "DEL-E1", "10")
    return pub.publicar(s["site"].connection)


def test_la_huella_es_la_del_contrato_publicado():
    assert pub.sellar(EJEMPLO_DE_MELLON)["hash"] == HUELLA_DE_MELLON


def test_la_bandeja_de_una_recepcion_es_un_flujo_entero(s):
    sobres = _recibir(s)
    assert sobres and pub.verificar_cadena(sobres) == []
    assert {sobre["stream"] for sobre in sobres} == {"muelle-dc-01"}
    assert [sobre["seq"] for sobre in sobres] == list(range(1, len(sobres) + 1))
    assert all(sobre["kind"] == "record" for sobre in sobres)
    conteo = next(sobre for sobre in sobres if sobre["event_type"] == "muelle.blind_count")
    assert conteo["actor"] == {"type": "person", "role": "contador", "seal": None}
    # La Costura normaliza la cantidad a cuatro decimales, como texto: el sobre no lleva numeros con coma.
    assert conteo["payload"]["lineas"] == [{"sku": "SKU-1", "unidad": "EA", "contado": "10.0000"}]
    assert conteo["objects"] == [{"type": "entrega", "id": "DEL-E1"}, {"type": "orden-de-compra", "id": "PO-E1"}]


def test_no_salen_credenciales_ni_dispositivos(s):
    texto = json.dumps(_recibir(s))
    assert "OP-001" not in texto
    assert "RF-01" not in texto


def test_con_clave_el_contador_queda_sellado(s):
    ordered_po(s, "PO-E1", (("SKU-1", "10", 1000),))
    site_receive(s, "PO-E1", "DEL-E1", "10")
    sobres = pub.publicar(s["site"].connection, clave_sello=b"clave de prueba")
    conteo = next(sobre for sobre in sobres if sobre["event_type"] == "muelle.blind_count")
    assert len(conteo["actor"]["seal"]) == 64
    assert "OP-001" not in json.dumps(sobres)


def test_lo_que_el_servidor_rechazo_es_un_alert(s):
    _recibir(s)
    consulta = f"SELECT {pub._COLUMNAS} FROM site_outbox ORDER BY seq_no LIMIT 1"  # noqa: S608
    renglon = list(s["site"].connection.execute(consulta).fetchone())
    renglon[7], renglon[8] = pub.RECHAZADO, "STALE_EVENT"
    evento = pub.de_renglon(renglon)
    assert evento["kind"] == "alert"
    assert evento["payload"]["rechazo"] == "STALE_EVENT"
    assert "el servidor lo rechazo (STALE_EVENT)" in evento["summary"]


def test_dos_entregas_siguen_la_misma_cadena(s):
    ordered_po(s, "PO-E1", (("SKU-1", "10", 1000),))
    site_receive(s, "PO-E1", "DEL-E1", "10")
    ordered_po(s, "PO-E2", (("SKU-1", "4", 1000),), when=T0 + timedelta(hours=1))
    site_receive(s, "PO-E2", "DEL-E2", "4", start=T0 + timedelta(hours=1))
    sobres = pub.publicar(s["site"].connection)
    assert pub.verificar_cadena(sobres) == []
    assert {sobre["objects"][0]["id"] for sobre in sobres} == {"DEL-E1", "DEL-E2"}


def test_ningun_numero_con_coma_entra_al_sobre():
    with pytest.raises(ValueError, match="coma flotante"):
        pub.huella({"peso": 1.5})


def test_el_archivo_es_un_sobre_canonico_por_linea(s, tmp_path):
    sobres = _recibir(s)
    ruta = tmp_path / "costura.jsonl"
    pub.escribir_jsonl(ruta, sobres)
    assert [json.loads(linea) for linea in ruta.read_text(encoding="utf-8").splitlines()] == sobres
