"""TDD test for Slice 5A: Kern event-envelope/1 publisher including Fleet, Sting, Doc, and Recovery."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

from nosilo_core.writeback_store import AppendOnlyJournal
from scm_agent import publicar_eventos
from scm_agent.autonomy import AutonomyLedger
from scm_agent.events import EventLedger


def _load_mellon_envelope_validator():
    ref = Path(
        os.environ.get("NARVI_MELLON_CONTRACT_PATH")
        or (Path(__file__).resolve().parents[2] / "contracts" / "event-envelope" / "envelope.py")
    )
    if not ref.is_file():
        pytest.skip("Reference envelope.py not found on disk")
    spec = importlib.util.spec_from_file_location("mellon_envelope_ref_s5a", ref)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_publicar_eventos_con_gobernanza_emits_all_five_slice_signals(tmp_path: Path) -> None:
    from examples.run_publicar_eventos import _avisos, _cola, _escrituras

    ev_db = tmp_path / "eventos.sqlite3"
    au_db = tmp_path / "autonomia.sqlite3"
    wr_db = tmp_path / "escrituras.sqlite3"
    out = tmp_path / "kern.jsonl"

    ev = EventLedger(ev_db)
    _avisos(ev)
    au = AutonomyLedger(au_db)
    _cola(au)
    au.close()
    wr = AppendOnlyJournal(wr_db)
    _escrituras(wr)
    wr.close()

    code = publicar_eventos.main(
        [
            "--eventos",
            str(ev_db),
            "--autonomia",
            str(au_db),
            "--escrituras",
            str(wr_db),
            "--con-gobernanza",
            "--salida",
            str(out),
        ]
    )
    assert code == 0
    mellon_env = _load_mellon_envelope_validator()
    sobres = mellon_env.read_jsonl(out)
    assert mellon_env.verify_stream(sobres) == []
    tipos = {s["event_type"] for s in sobres}
    assert any(t.startswith("agent.fleet.") for t in tipos)
    assert any(t.startswith("sting.canary.") for t in tipos)
    assert any(t.startswith("sting.irb12.") for t in tipos)
    assert any(t.startswith("sting.capture.") for t in tipos)
    assert any(t.startswith("doc.") for t in tipos)
    assert "delivery.recovery.proposal" in tipos
    assert "collections.dispute_pause" in tipos
