"""Una sola definicion de "stock negativo": la de ``jobs.quantity_audit`` con ``kind=LEVEL``.

``src/preflight`` no puede importar ``jobs`` (capas), asi que N1 cuenta ``stock < 0`` sobre el
mismo numero que leyo la planilla. Este test fija que ese conteo es el de ``audit_quantities``:
si alguien cambia una de las dos definiciones, se pone rojo.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
from hypothesis import given, settings
from hypothesis import strategies as st

from jobs.quantity_audit import LEVEL, audit_quantities
from src.preflight import N1
from webapp import cockpit_samples as samples
from webapp.preflight import informe_desde_payload, leer_stock


def _auditado(payload) -> int:
    frame = pd.DataFrame({"on_hand": [r.on_hand for r in payload["rows"]]})
    return audit_quantities(frame, quantity_col="on_hand", kind=LEVEL).n_negative


def test_las_muestras_del_cockpit_cuentan_igual(tmp_path):
    for s in samples.SAMPLES:
        (tmp_path / s.id).mkdir()
        payload = leer_stock(samples.build_sample(s.id, tmp_path / s.id))

        assert informe_desde_payload(payload).hallazgo(N1).conteo == _auditado(payload)


@settings(max_examples=50)
@given(stocks=st.lists(st.one_of(st.integers(-500, 500), st.floats(-500, 500, allow_nan=False)), min_size=1,
                       max_size=30))
def test_un_csv_cualquiera_cuenta_igual(stocks, tmp_path_factory):
    ruta: Path = tmp_path_factory.mktemp("q") / "stock.csv"
    filas = "".join(f"S-{i},{v},3,1\n" for i, v in enumerate(stocks))
    ruta.write_text("Codigo,Stock,Demanda Semanal,Costo\n" + filas, encoding="utf-8")

    payload = leer_stock(ruta)

    assert informe_desde_payload(payload).hallazgo(N1).conteo == _auditado(payload) == sum(v < 0 for v in stocks)
