"""Nivel 0 / Nivel 1 Offline 5-Minute Demo CLI for the Narvi Canonical Operational Trunk.

Thin CLI wrapper delegating report generation and vault fencing to ``webapp.trunk_demo_bundle``
so both HTTP (``webapp/corrida_nivel0.py``) and CLI share Layer-5 logic without upward imports.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any

RAIZ = Path(__file__).resolve().parent.parent
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))

from src.negotiation.contracts import DataFencingViolation  # noqa: E402
from src.simworld.coupled_shocks import SEED as DEFAULT_SHOCK_SEED  # noqa: E402
from webapp.trunk_demo_bundle import (  # noqa: E402
    DEFAULT_DEMO_SALT,
    DEFAULT_TIMESTAMP_UTC,
    DESTINO,
    PROHIBIDAS,
    _ascii,
    _destino_permitido,
    build_cold_csv_bundle,
    build_demo_bundle,
    default_demo_vault,
    render_html,
    render_markdown,
    write_trunk_demo_outputs,
)

__all__ = [
    "DEFAULT_DEMO_SALT",
    "DEFAULT_TIMESTAMP_UTC",
    "DESTINO",
    "PROHIBIDAS",
    "build_cold_csv_bundle",
    "build_demo_bundle",
    "build_parser",
    "default_demo_vault",
    "main",
    "render_html",
    "render_markdown",
    "write_trunk_demo_outputs",
]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Narvi Canonical Trunk offline Level-0 5-minute demo CLI (0 LLM, 0 network)."
    )
    p.add_argument("--demo", action="store_true", help="Run full offline synthetic + SimWorld demo.")
    p.add_argument("--seed", type=int, default=DEFAULT_SHOCK_SEED, help=f"Deterministic seed ({DEFAULT_SHOCK_SEED}).")
    p.add_argument("--stock", type=Path, help="Cold stock CSV path (Level-0 mode).")
    p.add_argument("--demand", type=Path, help="Cold demand/sales CSV path (Level-0 mode).")
    p.add_argument("--receipts", type=Path, help="Optional receipts portfolio CSV.")
    p.add_argument("--space", type=Path, help="Optional warehouse space m3 CSV.")
    p.add_argument("--agreed-prices", type=Path, dest="agreed_prices", help="Optional historical agreed_prices CSV.")
    p.add_argument("--physical-input", type=Path, dest="physical_input", help="Optional Level-0 physical CSV/XLSX folder or file.")
    p.add_argument("--timestamp-utc", default=DEFAULT_TIMESTAMP_UTC, help="Fixed RFC3339 UTC timestamp for deterministic envelopes.")
    p.add_argument("--out", type=Path, default=DESTINO, help=f"Output folder (default: {DESTINO}).")
    return p


def _resumen(report: dict[str, Any], out_dir: Path, elapsed_s: float) -> list[str]:
    pd = report["primary_dossier"]
    lines = [
        f"Trunk Demo ({report['mode']}): guided={pd['guided_status']} delta={pd['conservation_delta_e6']}",
        f"  verdicts: passed={7 - len(pd['violated_laws']) - len(pd['unevaluable_laws'])} "
        f"violations={len(pd['violated_laws'])} not_evaluable={len(pd['unevaluable_laws'])}",
        f"  event-envelope/1: {report['event_stream']['envelope_count']} envelopes, head={report['event_stream']['head_hash'][:16]}",
        f"  sha256_report={report['sha256_report'][:16]}",
        f"  out={out_dir / 'trunk_demo.html'} ({elapsed_s:.2f} s)",
    ]
    return [_ascii(line) for line in lines]


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.demo:
        if any(p is not None for p in (args.stock, args.demand, args.receipts, args.space, args.agreed_prices, args.physical_input)):
            parser.error("--demo cannot be combined with cold CSV flags (--stock/--demand/...)")
    else:
        if args.stock is None or args.demand is None:
            parser.error("pass --demo OR both --stock <csv> and --demand <csv>")

    start = time.perf_counter()
    try:
        out_dir = _destino_permitido(args.out)
        if args.demo:
            report, envelopes, vault = build_demo_bundle(
                seed=args.seed,
                timestamp_utc=args.timestamp_utc,
            )
        else:
            report, envelopes, vault = build_cold_csv_bundle(
                stock_csv=args.stock,
                demand_csv=args.demand,
                receipts_csv=args.receipts,
                space_csv=args.space,
                agreed_prices_csv=args.agreed_prices,
                physical_dir=args.physical_input,
                timestamp_utc=args.timestamp_utc,
            )
        write_trunk_demo_outputs(out_dir, report, envelopes, vault=vault)
    except (ValueError, FileNotFoundError, DataFencingViolation) as exc:
        print(f"ERROR: {_ascii(str(exc))}", file=sys.stderr)
        return 2

    elapsed = time.perf_counter() - start
    print("\n".join(_resumen(report, out_dir, elapsed)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
