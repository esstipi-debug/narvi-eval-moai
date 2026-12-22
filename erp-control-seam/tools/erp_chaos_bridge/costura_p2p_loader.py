"""Direct loader from pre-scaled erp-chaos-bench CSVs into Costura's canonical SQLite + P2P assertions."""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_COSTURA_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_COSTURA_SRC) not in sys.path:
    sys.path.insert(0, str(_COSTURA_SRC))

from erp_control_seam.adapters.level0 import p2p_assertions  # noqa: E402
from erp_control_seam.adapters.level0.canonical import COLUMNS, insert_rows, open_canonical  # noqa: E402
from erp_control_seam.tx import sqlite_tx  # noqa: E402

_INT_COLUMNS = frozenset({"line_no", "qty_e4", "unit_price_e6", "amount_minor", "elapsed_seconds"})
DEFAULT_IN_SCOPE_FROM = "2026-01-01"
DEFAULT_SPLIT_THRESHOLD_MINOR = 500_000


def _parse_csv_rows(csv_path: Path, kind: str) -> list[dict[str, Any]]:
    expected_cols = COLUMNS[kind]
    rows: list[dict[str, Any]] = []
    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        for line_num, raw in enumerate(reader, start=2):
            parsed: dict[str, Any] = {"source": csv_path.name, "source_row": line_num}
            for col in expected_cols:
                cell = raw.get(col)
                if cell is None or cell == "":
                    parsed[col] = None
                elif col in _INT_COLUMNS:
                    parsed[col] = int(cell)
                else:
                    parsed[col] = cell
            rows.append(parsed)
    return rows


def _normalize_thresholds(split_threshold_minor: Mapping[str, int] | int | None) -> dict[str, int]:
    if split_threshold_minor is None:
        return {"USD": DEFAULT_SPLIT_THRESHOLD_MINOR}
    if isinstance(split_threshold_minor, int):
        return {"USD": split_threshold_minor}
    return {str(k): int(v) for k, v in split_threshold_minor.items()}


def load_and_run_p2p(
    export_dir: Path,
    *,
    db_path: Path | str = ":memory:",
    in_scope_from: str = DEFAULT_IN_SCOPE_FROM,
    split_threshold_minor: Mapping[str, int] | int = DEFAULT_SPLIT_THRESHOLD_MINOR,
) -> dict[str, dict[str, Any]]:
    """Load pre-scaled Level-0 CSVs directly via canonical.insert_rows and run P2P assertions."""
    meta_path = export_dir / "l0_meta.json"
    meta_json = json.loads(meta_path.read_text(encoding="utf-8"))
    provided: list[str] = list(meta_json["provided"])
    columns_map: dict[str, list[str]] = dict(meta_json["columns"])

    if str(db_path) != ":memory:":
        db_file = Path(db_path)
        if db_file.exists():
            db_file.unlink()

    thresholds = _normalize_thresholds(split_threshold_minor)
    conn = open_canonical(db_path)
    try:
        with sqlite_tx(conn):
            meta_rows = [("provided", ",".join(provided))]
            for kind, cols in sorted(columns_map.items()):
                meta_rows.append((f"columns:{kind}", ",".join(cols)))
            conn.executemany("INSERT INTO l0_meta (key, value) VALUES (?, ?)", meta_rows)

            for kind in provided:
                csv_path = export_dir / f"{kind}.csv"
                parsed_rows = _parse_csv_rows(csv_path, kind)
                if parsed_rows:
                    insert_rows(conn, kind, parsed_rows)

        results = p2p_assertions.run_p2p_assertions(
            conn,
            in_scope_from=in_scope_from,
            split_threshold_minor=thresholds,
        )
        return {
            code: {
                "status": res.status,
                "violation_count": len(res.rows),
                "reason": res.reason,
            }
            for code, res in sorted(results.items())
        }
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load erp_export CSVs into Costura canonical SQLite and run P2P.")
    parser.add_argument("--export-dir", type=Path, required=True)
    parser.add_argument("--db-path", type=Path, default=None)
    parser.add_argument("--in-scope-from", default=DEFAULT_IN_SCOPE_FROM)
    parser.add_argument("--split-threshold-minor", type=int, default=DEFAULT_SPLIT_THRESHOLD_MINOR)
    args = parser.parse_args(argv)

    db_target: Path | str = args.db_path if args.db_path is not None else ":memory:"
    summary = load_and_run_p2p(
        args.export_dir,
        db_path=db_target,
        in_scope_from=args.in_scope_from,
        split_threshold_minor=args.split_threshold_minor,
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
