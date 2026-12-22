"""La demo de la capa habilitante (``examples/run_capa_habilitante.py``) corre offline, de punta a
punta, y muestra cada paso de la regla "el modelo propone; el codigo determinista dispone; la persona
nombrada firma" sobre datos de muestra y tiempo simulado."""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_demo():
    spec = importlib.util.spec_from_file_location(
        "run_capa_habilitante", ROOT / "examples" / "run_capa_habilitante.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_demo_runs_offline_and_shows_every_step(capsys):
    code = _load_demo().main([])

    out = capsys.readouterr().out
    assert code == 0
    for step in ("1. Propuestas", "2. Pasan directo", "3. Esperan firma", "4. Firma antes de tiempo",
                 "5. Firma con nombre", "6. Veto", "7. Ajuste de la banda", "8. Deshacer"):
        assert step in out
    assert "rechazado: tiempo minimo de inspeccion" in out
    assert "firma de c.mora" in out
    assert "rechazado: la calibracion no cabe en la carta C1" in out
    out.encode("ascii")  # consola cp1252: solo ASCII


def test_demo_result_adds_up():
    result = _load_demo().run(out=lambda *_: None)

    assert (result["directo"], result["en_cola"], result["firmado"], result["vetado"]) == (2, 2, 1, 1)
    assert result["banda_version_final"] == 2
    assert result["deshecho_ok"] is True


def test_demo_says_so_when_the_csv_leaves_nothing_to_sign(tmp_path, capsys):
    in_band = tmp_path / "en_banda.csv"
    in_band.write_text(
        "sku,demanda_diaria,desvio_diario,lead_time_dias,punto_de_pedido_actual,costo_unitario\n"
        "A,40,8,7,315,0.35\nB,12,4,10,141,2.10\n",
        encoding="utf-8",
    )

    code = _load_demo().main(["--csv", str(in_band)])

    out = capsys.readouterr().out
    assert code == 0
    assert "hacen falta al menos dos propuestas fuera de la banda" in out
    assert "4. Firma antes de tiempo" not in out


def test_demo_rejects_a_csv_without_the_columns_it_needs(tmp_path, capsys):
    bad = tmp_path / "malo.csv"
    bad.write_text("sku,demanda_diaria\nA,1\n", encoding="utf-8")

    code = _load_demo().main(["--csv", str(bad)])

    assert code == 2
    assert "faltan columnas" in capsys.readouterr().err
