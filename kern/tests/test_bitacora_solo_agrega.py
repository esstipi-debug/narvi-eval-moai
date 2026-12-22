"""La bitacora que solo agrega: aplicar y deshacer son dos renglones, y ninguno se borra.

Hasta el 2026-11-19 el registro de escrituras se pisaba (``INSERT OR REPLACE``) y al deshacer se
borraba (``DELETE``): no quedaba rastro de que algo se hubiera aplicado. Ahora, ademas de esa
tabla -- que sigue siendo la de idempotencia --, cada aplicar y cada deshacer agrega un renglon
a ``eventos``, encadenado por huella con el anterior. Alterar un renglon del medio rompe la
cadena: es evidencia de manipulacion, no imposibilidad (quien controla el archivo puede
reescribirlo entero).
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nosilo_core import writeback_store
from nosilo_core.writeback import AuditEntry
from nosilo_core.writeback_store import TIPO_APLICADO, TIPO_DESHECHO, AppendOnlyJournal, SqliteAuditLedger

_MODULO = Path(writeback_store.__file__).read_text(encoding="utf-8")


def _entrada(clave: str, por: str = "ana") -> AuditEntry:
    return AuditEntry(clave, "excel:planilla.xlsx", por, (("Stock", "F5", 3),))


def test_el_modulo_no_tiene_update_ni_delete_sobre_eventos():
    assert not re.search(r"UPDATE\s+eventos", _MODULO, re.IGNORECASE)
    assert not re.search(r"DELETE\s+FROM\s+eventos", _MODULO, re.IGNORECASE)


def test_sqlite_frena_un_cambio_o_un_borrado_directo(tmp_path):
    ledger = SqliteAuditLedger(tmp_path / "l.sqlite3")
    ledger.record(_entrada("k1"))
    ledger.close()

    conexion = sqlite3.connect(tmp_path / "l.sqlite3")
    with pytest.raises(sqlite3.DatabaseError, match="solo agrega"):
        conexion.execute("UPDATE eventos SET actor = 'otro'")
    with pytest.raises(sqlite3.DatabaseError, match="solo agrega"):
        conexion.execute("DELETE FROM eventos")
    conexion.close()


def test_aplicar_deshacer_y_reaplicar_deja_tres_renglones_y_la_cadena_cierra(tmp_path):
    ledger = SqliteAuditLedger(tmp_path / "l.sqlite3")

    ledger.record(_entrada("k1", "ana"), applied_at=100.0)
    ledger.forget("k1")
    ledger.record(_entrada("k1", "beto"), applied_at=300.0)

    eventos = ledger.events()
    assert [(e.seq, e.tipo, e.idempotency_key) for e in eventos] == [
        (1, TIPO_APLICADO, "k1"), (2, TIPO_DESHECHO, "k1"), (3, TIPO_APLICADO, "k1")]
    assert (eventos[0].actor, eventos[0].at, eventos[2].actor) == ("ana", 100.0, "beto")
    assert eventos[1].actor == ""  # el nucleo no sabe quien deshace
    assert eventos[1].prev_hash == eventos[0].hash and eventos[2].prev_hash == eventos[1].hash
    assert ledger.verify_chain() == []
    assert ledger.applied_keys() == {"k1"}


def test_olvidar_una_clave_que_no_estaba_no_agrega_nada(tmp_path):
    ledger = SqliteAuditLedger(tmp_path / "l.sqlite3")

    ledger.forget("nunca-aplicada")

    assert ledger.events() == []


def test_alterar_un_renglon_rompe_la_cadena(tmp_path):
    ruta = tmp_path / "l.sqlite3"
    ledger = SqliteAuditLedger(ruta)
    for clave in ("k1", "k2", "k3"):
        ledger.record(_entrada(clave))
    ledger.close()

    conexion = sqlite3.connect(ruta)
    conexion.execute("DROP TRIGGER eventos_sin_cambios")  # quien controla el archivo puede hacerlo
    conexion.execute("UPDATE eventos SET actor = 'otra persona' WHERE seq = 2")
    conexion.commit()
    conexion.close()

    problemas = SqliteAuditLedger(ruta).verify_chain()
    assert problemas and "2" in problemas[0]


def test_borrar_un_renglon_del_medio_rompe_la_cadena(tmp_path):
    ruta = tmp_path / "l.sqlite3"
    ledger = SqliteAuditLedger(ruta)
    for clave in ("k1", "k2", "k3"):
        ledger.record(_entrada(clave))
    ledger.close()

    conexion = sqlite3.connect(ruta)
    conexion.execute("DROP TRIGGER eventos_sin_borrar")
    conexion.execute("DELETE FROM eventos WHERE seq = 2")
    conexion.commit()
    conexion.close()

    assert SqliteAuditLedger(ruta).verify_chain()


def test_un_registro_viejo_sin_la_tabla_la_gana_al_abrirse(tmp_path):
    ruta = tmp_path / "viejo.sqlite3"
    conexion = sqlite3.connect(ruta)
    conexion.execute("CREATE TABLE applied (idempotency_key TEXT PRIMARY KEY, target TEXT NOT NULL,"
                     " approved_by TEXT NOT NULL, restore_json TEXT NOT NULL, applied_at REAL NOT NULL)")
    conexion.commit()
    conexion.close()

    ledger = SqliteAuditLedger(ruta)
    ledger.record(_entrada("k1"))

    assert [e.tipo for e in ledger.events()] == [TIPO_APLICADO]


def test_la_bitacora_suelta_guarda_clave_huella_quien_y_cuando(tmp_path):
    bitacora = AppendOnlyJournal(tmp_path / "b.sqlite3")

    evento = bitacora.append(TIPO_APLICADO, "excel-replenish-abc", target="cockpit", actor="ana",
                             content_hash="f" * 64, at=5.0)
    bitacora.close()

    (leido,) = AppendOnlyJournal(tmp_path / "b.sqlite3").events()
    assert leido == evento
    assert (leido.idempotency_key, leido.content_hash, leido.actor, leido.at) == ("excel-replenish-abc", "f" * 64,
                                                                                  "ana", 5.0)


def test_un_tipo_desconocido_se_rechaza(tmp_path):
    with pytest.raises(ValueError, match="tipo"):
        AppendOnlyJournal(tmp_path / "b.sqlite3").append("borrado", "k1")


_OPERACION = st.tuples(st.sampled_from(["aplicar", "deshacer"]), st.sampled_from(["k1", "k2", "k3"]))


@settings(max_examples=100)
@given(operaciones=st.lists(_OPERACION, max_size=25))
def test_el_estado_es_el_que_sale_de_recorrer_los_renglones(operaciones):
    ledger = SqliteAuditLedger(":memory:")
    for operacion, clave in operaciones:
        if operacion == "aplicar":
            ledger.record(_entrada(clave))
        else:
            ledger.forget(clave)

    estado: set[str] = set()
    for evento in ledger.events():
        (estado.add if evento.tipo == TIPO_APLICADO else estado.discard)(evento.idempotency_key)

    assert estado == ledger.applied_keys()
    assert ledger.verify_chain() == []
