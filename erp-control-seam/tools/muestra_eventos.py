"""Una corrida de muestra de la bandeja del muelle, publicada en el sobre comun.

Arma la pila de las pruebas (``tests/stack.py``) en una carpeta temporal, recibe dos entregas por el
sitio y publica la bandeja con ``erp_control_seam.publicar_eventos``. Es la muestra que lee la
Plataforma; no es una operacion real. Desde la raiz del repo:

    python tools/muestra_eventos.py --salida costura-muestra.jsonl
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(RAIZ / "src"), str(RAIZ / "tests")]

from stack import T0, close_stack, make_stack, ordered_po, site_receive  # noqa: E402

from erp_control_seam.publicar_eventos import escribir_jsonl, publicar, verificar_cadena  # noqa: E402


def run(salida: str | Path) -> list[dict]:
    """Recibe dos entregas, publica la bandeja en ``salida`` y la devuelve. ``ValueError`` si la cadena no cierra."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as carpeta:
        s = make_stack(Path(carpeta))
        try:
            ordered_po(s, "PO-M1", (("SKU-1", "40", 1000),))
            site_receive(s, "PO-M1", "DEL-M1", "40")
            una_hora_despues = T0 + timedelta(hours=1)
            ordered_po(s, "PO-M2", (("SKU-1", "12", 1000),), when=una_hora_despues)
            site_receive(s, "PO-M2", "DEL-M2", "12", start=una_hora_despues)
            sobres = publicar(s["site"].connection)
        finally:
            close_stack(s)
    errores = verificar_cadena(sobres)
    if errores:
        raise ValueError("; ".join(errores))
    escribir_jsonl(salida, sobres)
    return sobres


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Muestra: la bandeja del muelle en el sobre comun.")
    parser.add_argument("--salida", required=True, help="archivo JSON Lines del flujo")
    args = parser.parse_args(argv)
    sobres = run(args.salida)
    print(f"OK: {len(sobres)} sobres de costura-de-compras/{sobres[0]['stream']} en {args.salida}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
