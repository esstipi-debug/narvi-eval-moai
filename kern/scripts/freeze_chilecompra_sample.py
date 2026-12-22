"""Freeze a deterministic, SHA-256-verified dirty sample from an official ChileCompra monthly OC CSV.

Usage (offline):
    python scripts/freeze_chilecompra_sample.py path/to/raw_chilecompra.csv \\
        --out-dir data/external_benchmarks/chilecompra --rows 2000
"""

from __future__ import annotations

import argparse
import csv
import hashlib
from collections import Counter
from pathlib import Path

DEFAULT_OUT_DIR = Path("data/external_benchmarks/chilecompra")
DEFAULT_ROWS = 2000
CANDIDATE_ENCODINGS = ("utf-8-sig", "cp1252", "latin-1")
CANDIDATE_KEY_COLS = ("CodigoOC", "codigo_oc", "Codigo", "OC", "codigo")
CANDIDATE_CCY_COLS = ("TipoMoneda", "Moneda", "moneda", "tipo_moneda")


def _decode_csv_bytes(raw: bytes) -> tuple[str, str]:
    for enc in CANDIDATE_ENCODINGS:
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace"), "latin-1-replace"


def freeze_chilecompra_sample(
    source_csv: Path,
    *,
    out_dir: Path = DEFAULT_OUT_DIR,
    rows_limit: int = DEFAULT_ROWS,
    delimiter: str = ";",
) -> tuple[Path, Path, str]:
    """Deterministically slice ``rows_limit`` sorted rows preserving source dirtiness."""
    if rows_limit <= 0:
        raise ValueError(f"rows_limit must be > 0, got {rows_limit}")
    raw_bytes = source_csv.read_bytes()
    source_sha = hashlib.sha256(raw_bytes).hexdigest()
    decoded, used_encoding = _decode_csv_bytes(raw_bytes)

    reader = csv.reader(decoded.splitlines(), delimiter=delimiter)
    all_rows = list(reader)
    if not all_rows:
        raise ValueError(f"Empty CSV: {source_csv}")

    header = all_rows[0]
    body = all_rows[1:]
    key_idx = 0
    header_lower = [c.strip().lower() for c in header]
    for cand in CANDIDATE_KEY_COLS:
        if cand.lower() in header_lower:
            key_idx = header_lower.index(cand.lower())
            break

    indexed = list(enumerate(body))
    indexed.sort(key=lambda item: (item[1][key_idx].strip() if key_idx < len(item[1]) else "", item[0]))
    selected = [row for _, row in indexed[:rows_limit]]

    ccy_idx = None
    for cand in CANDIDATE_CCY_COLS:
        if cand.lower() in header_lower:
            ccy_idx = header_lower.index(cand.lower())
            break
    ccy_counts: Counter[str] = Counter()
    if ccy_idx is not None:
        for row in selected:
            ccy = row[ccy_idx].strip() if ccy_idx < len(row) else ""
            ccy_counts[ccy or "<EMPTY>"] += 1

    out_dir.mkdir(parents=True, exist_ok=True)
    out_csv = out_dir / "chilecompra_sample.csv"
    with out_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter=delimiter, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(selected)

    out_bytes = out_csv.read_bytes()
    out_sha = hashlib.sha256(out_bytes).hexdigest()
    prov_md = out_dir / "CHILECOMPRA_SAMPLE_PROVENANCE.md"
    prov_md.write_text(
        "\n".join(
            [
                "# ChileCompra Frozen Dirty Sample Provenance",
                "",
                f"- **Source file:** `{source_csv.name}`",
                f"- **Source encoding detected:** `{used_encoding}`",
                f"- **Source SHA-256:** `{source_sha}`",
                f"- **Frozen CSV:** `{out_csv.name}`",
                f"- **Frozen bytes:** `{len(out_bytes)}`",
                f"- **Frozen data rows:** `{len(selected)}`",
                f"- **Delimiter:** `{delimiter}`",
                f"- **Sort key column:** `{header[key_idx] if key_idx < len(header) else 'col_0'}`",
                f"- **Frozen SHA-256:** `{out_sha}`",
                f"- **Currency distribution:** `{dict(sorted(ccy_counts.items()))}`",
                "",
                "Raw decimals, mixed currencies, repeated headers, and dirty cell text are preserved verbatim.",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )
    return out_csv, prov_md, out_sha


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Freeze deterministic ChileCompra sample with SHA-256 provenance.")
    parser.add_argument("source_csv", type=Path, help="Path to official Datos Abiertos ChileCompra CSV export")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--rows", type=int, default=DEFAULT_ROWS)
    parser.add_argument("--delimiter", type=str, default=";")
    args = parser.parse_args(argv)
    out_csv, prov_md, digest = freeze_chilecompra_sample(
        args.source_csv,
        out_dir=args.out_dir,
        rows_limit=args.rows,
        delimiter=args.delimiter,
    )
    print(f"Frozen {out_csv} ({digest}) + {prov_md}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
