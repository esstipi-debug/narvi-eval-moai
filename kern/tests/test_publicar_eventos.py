"""Kern publica sus tres fuentes en el sobre comun: sin nombres de personas y con la cadena entera."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from nosilo_core.sobre import CLASES, CLASES_FIRMADAS, verificar_cadena
from nosilo_core.writeback_store import TIPO_APLICADO, TIPO_DESHECHO, AppendOnlyJournal
from scm_agent import publicar_eventos as pub
from scm_agent.autonomy import (
    STATUS_AUTO_EXECUTED,
    STATUS_ESCALATED,
    STATUS_EXPIRED,
    STATUS_PENDING,
    STATUS_REJECTED,
    AutonomyLedger,
)
from scm_agent.events import Event, EventLedger

RAIZ = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)
NOMBRE = "Ana Revisora"


def _en(minutos: int) -> datetime:
    return T0 + timedelta(minutes=minutos)


def _aviso(minutos: int = 0, **cambios) -> Event:
    datos = {
        "type": "rop_breach",
        "severity": "high",
        "source": "monitor",
        "dedup_key": f"k{minutos}",
        "sku": "SKU-1",
        "payload": {"posicion": 12.5},
        "ts": _en(minutos),
    }
    return Event(**{**datos, **cambios})


def _texto(sobres) -> str:
    return json.dumps(sobres, ensure_ascii=False)


def test_un_aviso_de_monitor_es_un_alert_sin_coma_flotante():
    [(momento, evento)] = pub.de_evento(_aviso())
    assert (momento, evento["kind"], evento["event_type"]) == (T0, "alert", "rop_breach")
    assert evento["objects"] == [{"type": "sku", "id": "SKU-1"}]
    assert evento["payload"]["datos"] == {"posicion": "12.5"}
    assert evento["actor"] == {"type": "system", "role": "monitor", "seal": None}


def test_un_aviso_con_datos_ilegibles_lo_dice():
    [(_, evento)] = pub.de_evento(_aviso(payload={}, payload_corrupt=True))
    assert evento["payload"]["datos_ilegibles"] is True


def test_la_cola_de_autonomia_da_ejecuciones_propuestas_firmas_y_alertas(tmp_path):
    cola = AutonomyLedger(tmp_path / "autonomia.sqlite3")
    cola.record(
        tier="T1",
        status=STATUS_AUTO_EXECUTED,
        event_type="excess_growing",
        event_id="e1",
        summary="Corre solo.",
        sku="SKU-3",
        tool="excess_obsolete",
        now=_en(0),
    )
    vetada = cola.record(
        tier="T2",
        status=STATUS_PENDING,
        event_type="rop_breach",
        event_id="e2",
        summary="Reponer 60.",
        sku="SKU-1",
        now=_en(1),
        ttl_seconds=3600,
    )
    cola.resolve(vetada.id, STATUS_REJECTED, NOMBRE, payload={"motivo": "x"}, now=_en(5))
    cola.record(
        tier="T3",
        status=STATUS_ESCALATED,
        event_type="lead_time_drift",
        event_id="e3",
        summary="Decide una persona.",
        sku="SKU-4",
        now=_en(9),
    )
    registros = cola.list_all()
    cola.close()
    sobres = pub.publicar(registros=registros)
    assert [s["kind"] for s in sobres] == ["execution", "proposal", "signature", "alert"]
    assert sobres[0]["signature_ref"] == "autorizacion-permanente:excess_growing"
    assert sobres[2]["payload"]["decision"] == "rechazada"
    assert sobres[2]["signature_ref"] == f"autonomia:{vetada.id}"
    assert sobres[2]["actor"] == {"type": "person", "role": "aprobador", "seal": None}
    assert NOMBRE not in _texto(sobres)
    assert verificar_cadena(sobres) == []


def test_lo_vencido_es_una_propuesta_y_un_aviso(tmp_path):
    cola = AutonomyLedger(tmp_path / "autonomia.sqlite3")
    cola.record(
        tier="T2",
        status=STATUS_PENDING,
        event_type="rop_breach",
        event_id="e1",
        summary="Reponer.",
        sku="SKU-1",
        now=_en(0),
        ttl_seconds=60,
    )
    cola.expire_stale(now=_en(10))
    [registro] = cola.list_all()
    cola.close()
    assert registro.status == STATUS_EXPIRED
    assert [s["kind"] for s in pub.publicar(registros=[registro])] == ["proposal", "alert"]


def test_con_clave_la_persona_queda_sellada_y_siempre_igual(tmp_path):
    cola = AutonomyLedger(tmp_path / "autonomia.sqlite3")
    for n in range(2):
        pendiente = cola.record(
            tier="T2",
            status=STATUS_PENDING,
            event_type="rop_breach",
            event_id=f"e{n}",
            summary="Reponer.",
            sku="SKU-1",
            now=_en(n),
            ttl_seconds=3600,
        )
        cola.resolve(pendiente.id, STATUS_REJECTED, NOMBRE, payload=None, now=_en(n + 1))
    registros = cola.list_all()
    cola.close()
    sobres = pub.publicar(registros=registros, clave_sello=b"clave de prueba")
    sellos = [s["actor"]["seal"] for s in sobres if s["kind"] == "signature"]
    assert len(sellos) == 2 and sellos[0] == sellos[1] and len(sellos[0]) == 64
    assert NOMBRE not in _texto(sobres)


def test_la_bitacora_da_ejecuciones_y_deshechos_con_su_propia_cadena(tmp_path):
    bitacora = AppendOnlyJournal(tmp_path / "escrituras.sqlite3")
    aplicada = bitacora.append(
        TIPO_APLICADO, "k1", target="SKU-1/punto_de_pedido", actor=NOMBRE, content_hash="c" * 64, at=_en(0).timestamp()
    )
    bitacora.append(
        TIPO_DESHECHO, "k1", target="SKU-1/punto_de_pedido", actor="auto", content_hash="c" * 64, at=_en(2).timestamp()
    )
    filas = bitacora.events()
    bitacora.close()
    sobres = pub.publicar(escrituras=filas)
    assert [s["kind"] for s in sobres] == ["execution", "undo"]
    assert sobres[0]["payload"]["bitacora_hash"] == aplicada.hash
    assert all(s["signature_ref"] == "escritura:k1" for s in sobres)
    assert [s["actor"]["type"] for s in sobres] == ["person", "system"]
    assert NOMBRE not in _texto(sobres)


def test_las_tres_fuentes_van_en_orden_de_tiempo(tmp_path):
    cola = AutonomyLedger(tmp_path / "autonomia.sqlite3")
    cola.record(
        tier="T3",
        status=STATUS_ESCALATED,
        event_type="lead_time_drift",
        event_id="e1",
        summary="Decide una persona.",
        now=_en(1),
    )
    registros = cola.list_all()
    cola.close()
    bitacora = AppendOnlyJournal(tmp_path / "escrituras.sqlite3")
    bitacora.append(TIPO_APLICADO, "k1", target="x", actor="auto", content_hash="c" * 64, at=_en(3).timestamp())
    filas = bitacora.events()
    bitacora.close()
    sobres = pub.publicar(eventos=[_aviso(2)], registros=registros, escrituras=filas)
    assert [s["occurred_at"] for s in sobres] == [
        "2026-11-22T12:01:00Z",
        "2026-11-22T12:02:00Z",
        "2026-11-22T12:03:00Z",
    ]
    assert verificar_cadena(sobres) == []


def test_publicar_desde_los_archivos_y_una_fuente_que_no_existe(tmp_path):
    EventLedger(tmp_path / "eventos.sqlite3").emit(_aviso())
    assert len(pub.publicar_desde(eventos=tmp_path / "eventos.sqlite3")) == 1
    with pytest.raises(FileNotFoundError, match="no existe la fuente"):
        pub.publicar_desde(autonomia=tmp_path / "no-esta.sqlite3")


def test_la_linea_de_comandos(tmp_path, capsys):
    EventLedger(tmp_path / "eventos.sqlite3").emit(_aviso())
    salida = tmp_path / "kern.jsonl"
    assert pub.main(["--eventos", str(tmp_path / "eventos.sqlite3"), "--salida", str(salida)]) == 0
    assert "OK: 1 sobres de kern/operacion" in capsys.readouterr().out
    assert len(salida.read_text(encoding="utf-8").splitlines()) == 1
    assert pub.main(["--autonomia", str(tmp_path / "no-esta.sqlite3"), "--salida", str(salida)]) == 1
    with pytest.raises(SystemExit):
        pub.main(["--salida", str(salida)])


def _corrida_de_muestra():
    spec = importlib.util.spec_from_file_location("run_publicar_eventos", RAIZ / "examples" / "run_publicar_eventos.py")
    modulo = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = modulo
    spec.loader.exec_module(modulo)
    return modulo


def test_la_corrida_de_muestra_publica_un_flujo_entero_y_sin_nombres(tmp_path):
    muestra = _corrida_de_muestra()
    salida = tmp_path / "kern-demo.jsonl"
    sobres = muestra.run(salida)
    clases = [s["kind"] for s in sobres]
    assert set(clases) == {"alert", "execution", "proposal", "signature", "undo"} and set(clases) <= set(CLASES)
    assert all(s["signature_ref"] for s in sobres if s["kind"] in CLASES_FIRMADAS)
    assert verificar_cadena(sobres) == []
    assert muestra.REVISORA not in salida.read_text(encoding="utf-8")
    assert [json.loads(linea) for linea in salida.read_text(encoding="utf-8").splitlines()] == sobres
