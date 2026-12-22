"""Lo que se escribe sin firma por transaccion tiene que decir quien lo autorizo, y un changeset tiene
que poder esperar en una cola sin cambiar de contenido.

- ``writeback.apply(..., authorized_by=...)``: el audit de un auto-apply cita la autoridad que lo
  permitio (la carta y la banda de ``nosilo_core.edge_policy``) en vez de un ``"auto"`` mudo.
- ``changeset_to_dict`` / ``changeset_from_dict``: ida y vuelta por JSON sin tocar el ``content_hash``,
  que es lo que ata una aprobacion al contenido exacto. Un valor que JSON no devuelve igual se rechaza
  al guardar, no al aprobar.
"""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest

from nosilo_core import writeback


class _RecordingStore(writeback.InMemoryStore):
    """Guarda con que nombre se escribio cada changeset."""

    def __init__(self, records):
        super().__init__(records)
        self.committed_by: list[str] = []

    def commit(self, changeset, approved_by):
        self.committed_by.append(approved_by)
        return super().commit(changeset, approved_by)


def _changeset(store, *, after=120, key="k-auth"):
    return writeback.stage(store, "erp", {"SKU-A": {"reorder_point": after}},
                           risk_tier=writeback.TIER_REVERSIBLE, idempotency_key=key)


def test_auto_apply_records_the_cited_authority():
    store = _RecordingStore({"SKU-A": {"reorder_point": 100}})

    writeback.apply(store, _changeset(store), now=0.0, auto_apply_reversible=True,
                    authorized_by="carta C1@v1 (firma a.rojas)")

    assert store.committed_by == ["carta C1@v1 (firma a.rojas)"]


def test_auto_apply_without_authority_still_says_auto():
    store = _RecordingStore({"SKU-A": {"reorder_point": 100}})

    writeback.apply(store, _changeset(store), now=0.0, auto_apply_reversible=True)

    assert store.committed_by == ["auto"]


def test_a_signed_approval_wins_over_a_cited_authority():
    store = _RecordingStore({"SKU-A": {"reorder_point": 100}})
    cs = _changeset(store)

    writeback.apply(store, cs, approval=writeback.approve(cs, "m.rios", now=0.0), now=1.0,
                    authorized_by="carta C1@v1 (firma a.rojas)")

    assert store.committed_by == ["m.rios"]


def test_an_unverified_approval_name_is_not_recorded_on_the_auto_path():
    store = _RecordingStore({"SKU-A": {"reorder_point": 100}})
    cs = _changeset(store)
    forged = writeback.Approval(cs.idempotency_key, cs.content_hash, "the.CEO", 10**12, "firma-inventada")

    writeback.apply(store, cs, approval=forged, now=0.0, auto_apply_reversible=True,
                    authorized_by="carta C1@v1 (firma a.rojas)")

    assert store.committed_by == ["carta C1@v1 (firma a.rojas)"]


def test_changeset_round_trip_keeps_content_hash():
    store = writeback.InMemoryStore({"SKU-A": {"reorder_point": 100, "nota": "vieja", "activo": True}})
    cs = writeback.stage(
        store, "erp",
        {"SKU-A": {"reorder_point": 120.5, "nota": "nueva", "activo": False, "campo_nuevo": 7}},
        risk_tier=writeback.TIER_REVERSIBLE, idempotency_key="k-ida-vuelta", reason="prueba",
    )

    back = writeback.changeset_from_dict(json.loads(json.dumps(writeback.changeset_to_dict(cs))))

    assert back == cs
    assert back.content_hash == cs.content_hash


def test_changeset_round_trip_keeps_absent():
    cs = writeback.Changeset("erp", (writeback.Change("SKU-A", "x", writeback.ABSENT, 1),),
                             writeback.TIER_REVERSIBLE, "k-absent")

    back = writeback.changeset_from_dict(json.loads(json.dumps(writeback.changeset_to_dict(cs))))

    assert back.changes[0].before is writeback.ABSENT


@pytest.mark.parametrize("bad", [Decimal("1.5"), float("nan"), float("inf"), date(2026, 10, 31), [1, 2]])
def test_changeset_to_dict_rejects_non_json_values(bad):
    cs = writeback.Changeset("erp", (writeback.Change("SKU-A", "reorder_point", 100, bad),),
                             writeback.TIER_REVERSIBLE, "k-malo")

    with pytest.raises(ValueError, match="no se puede guardar"):
        writeback.changeset_to_dict(cs)


def test_changeset_from_dict_rejects_a_shape_it_does_not_know():
    with pytest.raises(ValueError, match="changeset guardado invalido"):
        writeback.changeset_from_dict({"target": "erp", "changes": "no es una lista"})
