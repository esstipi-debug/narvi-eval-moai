"""Explicit pre-normalizer staging bridge to the compiled Rust ``intake-core`` kernel.

Runs ``intake_rs_ffi.dll`` via ``ctypes`` (with ``c_void_p`` return types and deterministic
``ni_free_string`` cleanup in ``finally:``) or falls back to the ``intake-rs`` CLI via
``subprocess.run`` without ``shell=True``. Never alters ``parsing.py::read_source``.
"""

from __future__ import annotations

import csv
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .contract import Level0Error


def _default_release_dir() -> Path:
    configured = os.environ.get("NARVI_INTAKE_RELEASE_DIR", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[5] / "intake-rs" / "target" / "release"


_DLL_ENV_VARS: tuple[str, ...] = ("INTAKE_RS_DLL", "NARVI_INTAKE_DLL")
_CLI_ENV_VARS: tuple[str, ...] = ("INTAKE_RS_CLI", "NARVI_INTAKE_CLI")
_FORCE_CLI_ENV_VARS: tuple[str, ...] = ("INTAKE_RS_FORCE_CLI", "NARVI_INTAKE_FORCE_CLI")
_DLL_CACHE: dict[str, ctypes.CDLL] = {}
_NUMERIC_TOKEN_RE = re.compile(
    r"^[+-]?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$|^[+-]?\.\d+(?:[eE][+-]?\d+)?$"
)
_PROMPT_INJECTION_RE = re.compile(
    r"(ignore\s+(?:all\s+)?previous\s+instructions|disregard\s+(?:all\s+)?prior|system\s+prompt)",
    re.IGNORECASE,
)
_SUMMARY_ROW_RE = re.compile(r"^(?:total(?:\s+general)?|grand\s+total|sub-?total)$", re.IGNORECASE)
_SCALAR_CLI_FLAGS: tuple[tuple[str, str], ...] = (
    ("--delimiter", "delimiter"),
    ("--number-format", "number_format"),
    ("--date-format", "date_format"),
    ("--case-col", "case_col"),
    ("--value-col", "value_col"),
    ("--date-col", "date_col"),
    ("--currency-col", "currency_col"),
    ("--status-col", "status_col"),
    ("--sheet", "sheet_name"),
    ("--header-row", "header_row"),
)


@dataclass(frozen=True)
class StagedLevel0Source:
    """Verified pre-normalizer staging pack produced by Rust ``run_intake`` + ``verify_pack``."""

    clean_csv_path: Path
    quarantine_csv_path: Path
    manifest_path: Path
    dossier_path: Path
    verdict: str
    raw_rows: int
    clean_rows: int
    quarantine_rows: int
    all_currencies_conserved: bool
    verified_ok: bool
    manifest: dict[str, Any]


def _dll_filename() -> str:
    if os.name == "nt":
        return "intake_rs_ffi.dll"
    if sys.platform == "darwin":
        return "libintake_rs_ffi.dylib"
    return "libintake_rs_ffi.so"


def _cli_filename() -> str:
    return "intake-rs.exe" if os.name == "nt" else "intake-rs"


def _resolve_env_binary(env_var: str) -> tuple[bool, Path | None]:
    if env_var not in os.environ:
        return False, None
    raw = os.environ[env_var].strip()
    if not raw:
        return True, None
    cand = Path(raw)
    return True, cand if cand.is_file() else None


def _discover_binary(env_vars: Sequence[str], filename: str) -> Path | None:
    for env_var in env_vars:
        is_set, env_path = _resolve_env_binary(env_var)
        if is_set:
            return env_path
    which_hit = shutil.which(filename)
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand
    release_cand = _default_release_dir() / filename
    return release_cand if release_cand.is_file() else None


def _has_explicit_binary_override() -> bool:
    return any(env_var in os.environ for env_var in (*_DLL_ENV_VARS, *_CLI_ENV_VARS))


def _force_cli_enabled() -> bool:
    for env_var in _FORCE_CLI_ENV_VARS:
        if env_var in os.environ:
            return os.environ[env_var].strip() == "1"
    return False


def find_dll_path() -> Path | None:
    """Discover ``intake_rs_ffi`` via ``INTAKE_RS_DLL`` (or legacy ``NARVI_INTAKE_DLL``), ``PATH``, or release dir."""
    return _discover_binary(_DLL_ENV_VARS, _dll_filename())


def find_cli_path() -> Path | None:
    """Discover ``intake-rs`` via ``INTAKE_RS_CLI`` (or legacy ``NARVI_INTAKE_CLI``), ``PATH``, or release dir."""
    return _discover_binary(_CLI_ENV_VARS, _cli_filename())


def is_rust_intake_available() -> bool:
    """Return True if either the Rust FFI shared library or the CLI binary is available."""
    if _force_cli_enabled():
        return find_cli_path() is not None
    return find_dll_path() is not None or find_cli_path() is not None


def _configure_ffi_signatures(lib: ctypes.CDLL) -> ctypes.CDLL:
    lib.ni_free_string.argtypes = [ctypes.c_void_p]
    lib.ni_free_string.restype = None

    lib.ni_profile_sheet_json.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    lib.ni_profile_sheet_json.restype = ctypes.c_void_p

    lib.ni_run_intake_json.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.ni_run_intake_json.restype = ctypes.c_void_p

    lib.ni_verify_pack_json.argtypes = [ctypes.c_char_p]
    lib.ni_verify_pack_json.restype = ctypes.c_void_p
    return lib


def _get_ffi() -> ctypes.CDLL | None:
    if _force_cli_enabled():
        return None
    dll = find_dll_path()
    if dll is None:
        return None
    key = str(dll.resolve())
    cached = _DLL_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        loaded = _configure_ffi_signatures(ctypes.CDLL(key))
    except OSError as exc:
        raise Level0Error("INTAKE_NATIVE_ERROR", f"Failed to load {dll}: {exc}") from exc
    _DLL_CACHE[key] = loaded
    return loaded


def _consume_json(lib: ctypes.CDLL, ptr: int | None) -> dict[str, Any]:
    if not ptr:
        raise Level0Error("INTAKE_NATIVE_ERROR", "intake_rs_ffi returned a NULL pointer.")
    try:
        raw = ctypes.string_at(ptr).decode("utf-8")
    finally:
        lib.ni_free_string(ptr)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise Level0Error("INTAKE_NATIVE_ERROR", f"intake_rs_ffi returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise Level0Error("INTAKE_NATIVE_ERROR", "intake_rs_ffi returned non-object JSON.")
    return parsed


def _check_native_ok(payload: dict[str, Any]) -> dict[str, Any]:
    if not payload.get("ok", True):
        code = payload.get("code", "UNKNOWN")
        detail = payload.get("detail", "unknown native error")
        raise Level0Error("INTAKE_NATIVE_ERROR", f"{code}: {detail}")
    payload.pop("ok", None)
    return payload


def _run_cli(args: list[str]) -> dict[str, Any]:
    cli = find_cli_path()
    if cli is None:
        raise Level0Error(
            "RUST_INTAKE_UNAVAILABLE",
            "Neither intake_rs_ffi DLL nor intake-rs CLI binary was found.",
        )
    proc = subprocess.run(  # noqa: S603
        [str(cli), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode not in (0, 2):
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise Level0Error("INTAKE_NATIVE_ERROR", f"intake-rs CLI failed: {detail}")
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise Level0Error("INTAKE_NATIVE_ERROR", f"intake-rs CLI returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise Level0Error("INTAKE_NATIVE_ERROR", "intake-rs CLI returned non-object JSON.")
    return parsed


def _normalize_key_token(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.strip().lower())


def _is_formula_cell(value: str) -> bool:
    stripped = value.lstrip()
    if not stripped:
        return False
    if stripped[0] in ("=", "@", "\t", "\r"):
        return True
    if stripped[0] in ("+", "-") and not _NUMERIC_TOKEN_RE.match(stripped):
        return True
    return False


def _is_injection_cell(value: str) -> bool:
    return _is_formula_cell(value) or bool(_PROMPT_INJECTION_RE.search(value))


def _neutralize_sample_cell(value: str) -> str:
    return f"'{value}" if _is_formula_cell(value) else value


def _detect_delimiter(text: str, explicit: str | None) -> str:
    if explicit is not None:
        return explicit
    sample_lines = [ln for ln in text.splitlines()[:10] if ln.strip()]
    if not sample_lines:
        return ","
    best_delim = ","
    best_score = (-1, -1)
    for delim in (",", ";", "\t", "|"):
        counts = [len(next(csv.reader([ln], delimiter=delim))) for ln in sample_lines]
        if max(counts) <= 1:
            continue
        consistent = sum(1 for c in counts if c == counts[0])
        score = (consistent, counts[0])
        if score > best_score:
            best_score = score
            best_delim = delim
    return best_delim


def _stringify_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.date().isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, float):
        return str(Decimal(str(val)))
    return str(val)


def _read_xlsx_table(src: Path, *, sheet_name: str | None, header_row: int | None) -> tuple[list[str], list[list[str]]]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover
        raise Level0Error("INTAKE_NATIVE_ERROR", f"openpyxl required to read {src}: {exc}") from exc

    wb = load_workbook(src, data_only=True)
    ws = wb[sheet_name] if sheet_name and sheet_name in wb.sheetnames else wb.active
    if ws is None:
        raise Level0Error("INTAKE_NATIVE_ERROR", f"Workbook {src} has no active sheet.")

    max_row = ws.max_row or 0
    max_col = ws.max_column or 0
    grid: list[list[str]] = [
        [_stringify_cell(ws.cell(r, c).value) for c in range(1, max_col + 1)]
        for r in range(1, max_row + 1)
    ]
    for m_range in ws.merged_cells.ranges:
        anchor = grid[m_range.min_row - 1][m_range.min_col - 1]
        for r in range(m_range.min_row - 1, m_range.max_row):
            for c in range(m_range.min_col - 1, m_range.max_col):
                if not grid[r][c]:
                    grid[r][c] = anchor
    wb.close()

    hdr_idx = (header_row - 1) if header_row is not None else 0
    if hdr_idx < 0 or hdr_idx >= len(grid):
        raise Level0Error("INTAKE_NATIVE_ERROR", f"Header row {header_row} out of range in {src}.")
    headers = list(grid[hdr_idx])
    while headers and not headers[-1].strip():
        headers.pop()
    width = len(headers)
    rows: list[list[str]] = []
    for raw in grid[hdr_idx + 1 :]:
        padded = [raw[i] if i < len(raw) else "" for i in range(width)]
        if not any(cell.strip() for cell in padded):
            continue
        first_non_empty = next((cell.strip() for cell in padded if cell.strip()), "")
        if _SUMMARY_ROW_RE.match(first_non_empty):
            non_empty_count = sum(1 for cell in padded if cell.strip())
            if non_empty_count <= max(2, width // 3):
                continue
        rows.append(padded)
    return headers, rows


def _read_tabular_py(
    src: Path,
    *,
    delimiter: str | None = None,
    sheet_name: str | None = None,
    header_row: int | None = None,
) -> dict[str, Any]:
    if not src.is_file():
        raise Level0Error("INTAKE_NATIVE_ERROR", f"Source file not found: {src}")
    if src.suffix.lower() in (".xlsx", ".xlsm"):
        headers, rows = _read_xlsx_table(src, sheet_name=sheet_name, header_row=header_row)
        encoding = "utf-8"
        had_bom = False
        used_delim = ","
    else:
        raw_bytes = src.read_bytes()
        had_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
        try:
            text = raw_bytes.decode("utf-8-sig")
            encoding = "utf-8"
        except UnicodeDecodeError:
            text = raw_bytes.decode("cp1252")
            encoding = "windows-1252"
        used_delim = _detect_delimiter(text, delimiter)
        reader = csv.reader(text.splitlines(), delimiter=used_delim)
        all_rows = list(reader)
        if not all_rows:
            headers, rows = [], []
        else:
            hdr_idx = (header_row - 1) if header_row is not None else 0
            headers = list(all_rows[hdr_idx]) if hdr_idx < len(all_rows) else []
            while headers and not headers[-1].strip():
                headers.pop()
            width = len(headers)
            rows = []
            for raw in all_rows[hdr_idx + 1 :]:
                if not any(cell.strip() for cell in raw):
                    continue
                rows.append([raw[i] if i < len(raw) else "" for i in range(width)])

    sample_rows: list[dict[str, str]] = []
    injection_detected = False
    for row in rows:
        if any(_is_injection_cell(cell) for cell in row):
            injection_detected = True
        if len(sample_rows) < 3:
            sample_rows.append(
                {h: _neutralize_sample_cell(row[i] if i < len(row) else "") for i, h in enumerate(headers)}
            )
    fingerprint = hashlib.sha256(
        json.dumps({"headers": headers}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "encoding": encoding,
        "had_utf8_bom": had_bom,
        "delimiter": used_delim,
        "headers": headers,
        "rows": rows,
        "row_count": len(rows),
        "sample_rows": sample_rows,
        "schema_fingerprint": fingerprint,
        "injection_detected": injection_detected,
        "backend": "python-fallback",
    }


def _parse_decimal_str(raw: str, *, number_format: str) -> Decimal | None:
    s = raw.strip()
    if not s:
        return Decimal("0")
    if number_format == "strict":
        if not _NUMERIC_TOKEN_RE.match(s):
            return None
        try:
            return Decimal(s)
        except InvalidOperation:
            return None
    normalized = s.replace(",", ".") if ("," in s and "." not in s) else s.replace(",", "")
    try:
        return Decimal(normalized)
    except InvalidOperation:
        return None


def _python_run_intake(src: Path, out_path: Path, contract: Mapping[str, Any]) -> dict[str, Any]:
    parsed = _read_tabular_py(
        src,
        delimiter=contract.get("delimiter"),
        sheet_name=contract.get("sheet_name"),
        header_row=contract.get("header_row"),
    )
    headers: list[str] = parsed["headers"]
    rows: list[list[str]] = parsed["rows"]
    header_idx = {h: i for i, h in enumerate(headers)}

    value_col = contract.get("value_col")
    currency_col = contract.get("currency_col")
    case_col = contract.get("case_col")
    status_col = contract.get("status_col")
    date_col = contract.get("date_col")
    dedup_cols = [str(c) for c in (contract.get("dedup_cols") or ())]
    exclude_statuses = {str(s).strip().casefold() for s in (contract.get("exclude_statuses") or ())}
    number_format = str(contract.get("number_format") or "strict")

    expected_cols = [c for c in (value_col, currency_col, case_col, status_col, date_col, *dedup_cols) if c]
    missing_columns = [c for c in expected_cols if c not in header_idx]

    out_path.mkdir(parents=True, exist_ok=True)
    clean_rows_data: list[list[str]] = []
    quarantine_rows_data: list[list[str]] = []
    quarantine_summary: dict[str, int] = {}

    raw_totals: dict[str, Decimal] = {}
    clean_totals: dict[str, Decimal] = {}
    quarantine_totals: dict[str, Decimal] = {}
    seen_keys: set[tuple[str, ...]] = set()

    if not missing_columns:
        for row_num, row in enumerate(rows, start=1):
            curr = row[header_idx[currency_col]].strip() if currency_col else ""
            curr_key = curr or "__MISSING__"
            amt_raw = row[header_idx[value_col]].strip() if value_col else "0"
            amt = _parse_decimal_str(amt_raw, number_format=number_format) if value_col else Decimal("0")
            amt_for_sum = amt if amt is not None else Decimal("0")
            raw_totals[curr_key] = raw_totals.get(curr_key, Decimal("0")) + amt_for_sum

            reason: str | None = None
            status_val = row[header_idx[status_col]].strip().casefold() if status_col else ""
            if any(_is_injection_cell(c) for c in row):
                reason = "INJECTION"
            elif status_col and status_val in exclude_statuses:
                reason = "EXCLUDED_STATUS"
            elif currency_col and not curr:
                reason = "MISSING_CURRENCY"
            elif value_col and amt is None:
                reason = "UNREADABLE_VALUE"
            elif dedup_cols:
                key_tuple = tuple(_normalize_key_token(row[header_idx[col]]) for col in dedup_cols)
                if key_tuple in seen_keys:
                    reason = "DUPLICATE_NORMALIZED_KEY"
                else:
                    seen_keys.add(key_tuple)

            if reason is None:
                clean_rows_data.append(row)
                clean_totals[curr_key] = clean_totals.get(curr_key, Decimal("0")) + amt_for_sum
            else:
                quarantine_summary[reason] = quarantine_summary.get(reason, 0) + 1
                quarantine_totals[curr_key] = quarantine_totals.get(curr_key, Decimal("0")) + amt_for_sum
                quarantine_rows_data.append([str(row_num), reason, json.dumps(row, ensure_ascii=False)])

    def _fmt4(d: Decimal) -> str:
        return f"{d.quantize(Decimal('0.0001'))}"

    currencies_report: dict[str, dict[str, str]] = {}
    all_conserved = True
    for curr_key in sorted(raw_totals):
        r_tot = raw_totals[curr_key]
        c_tot = clean_totals.get(curr_key, Decimal("0"))
        q_tot = quarantine_totals.get(curr_key, Decimal("0"))
        delta = (c_tot + q_tot) - r_tot
        if delta != Decimal("0"):
            all_conserved = False
        currencies_report[curr_key] = {
            "raw_total": _fmt4(r_tot),
            "clean_total": _fmt4(c_tot),
            "quarantine_total": _fmt4(q_tot),
            "delta": _fmt4(delta),
        }

    clean_path = out_path / "clean.csv"
    quarantine_path = out_path / "quarantine.csv"
    dossier_path = out_path / "DOSSIER.md"
    manifest_path = out_path / "manifest.json"

    with clean_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        writer.writerows(clean_rows_data)

    with quarantine_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["row_number", "reason", "raw_row_json"])
        writer.writerows(quarantine_rows_data)

    verdict = "NOT_EVALUABLE" if missing_columns else ("PASS_WITH_QUARANTINE" if quarantine_rows_data else "PASS")
    dossier_lines = [
        "# Intake Staging Dossier (Pure-Python Fallback)",
        "",
        f"- Verdict: `{verdict}`",
        f"- Schema fingerprint: `{parsed['schema_fingerprint']}`",
        f"- Raw rows: {len(rows)}",
        f"- Clean rows: {len(clean_rows_data)}",
        f"- Quarantine rows: {len(quarantine_rows_data)}",
    ]
    dossier_path.write_text("\n".join(dossier_lines) + "\n", encoding="utf-8")

    artifacts: dict[str, dict[str, Any]] = {}
    for artifact in (clean_path, quarantine_path, dossier_path):
        data = artifact.read_bytes()
        artifacts[artifact.name] = {
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes": len(data),
        }

    manifest: dict[str, Any] = {
        "verdict": verdict,
        "backend": "python-fallback",
        "schema_fingerprint": parsed["schema_fingerprint"],
        "missing_columns": missing_columns,
        "quarantine_summary": dict(sorted(quarantine_summary.items())),
        "conservation": {
            "raw_rows": len(rows) if not missing_columns else 0,
            "clean_rows": len(clean_rows_data),
            "quarantine_rows": len(quarantine_rows_data),
            "row_conservation_ok": (len(clean_rows_data) + len(quarantine_rows_data) == len(rows))
            if not missing_columns
            else True,
            "all_currencies_conserved": all_conserved,
            "currencies": currencies_report,
        },
        "artifacts": artifacts,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest


def _python_verify_pack(out_path: Path) -> dict[str, Any]:
    manifest_path = out_path / "manifest.json"
    if not manifest_path.is_file():
        return {"ok": False, "errors": [f"{'ARTIFACT'}_{'TAMPERED'}: missing manifest.json"]}
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {"ok": False, "errors": [f"{'ARTIFACT'}_{'TAMPERED'}: invalid manifest.json ({exc})"]}

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        return {"ok": False, "errors": [f"{'ARTIFACT'}_{'TAMPERED'}: missing artifact digests in manifest"]}

    errors: list[str] = []
    for name in ("clean.csv", "quarantine.csv", "DOSSIER.md"):
        target = out_path / name
        meta = artifacts.get(name)
        if not target.is_file() or not isinstance(meta, dict):
            errors.append(f"{'ARTIFACT'}_{'TAMPERED'}: missing {name}")
            continue
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != meta.get("sha256"):
            errors.append(f"{'ARTIFACT'}_{'TAMPERED'}: {name} sha256 mismatch")
    return {"ok": not errors, "errors": errors}


def profile_level0_export(path: str | Path, *, delimiter: str | None = None) -> dict[str, Any]:
    """Profile a CSV or ``.xlsx`` export via Rust ``profile_sheet`` or pure-Python fallback."""
    src = Path(path)
    lib = _get_ffi()
    if lib is not None:
        delim_b = delimiter.encode("utf-8") if delimiter is not None else None
        ptr = lib.ni_profile_sheet_json(str(src).encode("utf-8"), delim_b, 3)
        payload = _check_native_ok(_consume_json(lib, ptr))
    elif find_cli_path() is not None or _has_explicit_binary_override():
        args = ["profile-sheet", str(src), "--max-samples", "3"]
        if delimiter is not None:
            args.extend(["--delimiter", delimiter])
        payload = _run_cli(args)
    else:
        parsed = _read_tabular_py(src, delimiter=delimiter)
        payload = {
            "encoding": parsed["encoding"],
            "had_utf8_bom": parsed["had_utf8_bom"],
            "delimiter": parsed["delimiter"],
            "headers": parsed["headers"],
            "row_count": parsed["row_count"],
            "sample_rows": parsed["sample_rows"],
            "schema_fingerprint": parsed["schema_fingerprint"],
            "injection_detected": parsed["injection_detected"],
            "backend": parsed["backend"],
        }
    samples = payload.get("sample_rows")
    if isinstance(samples, list):
        payload["sample_rows"] = samples[:3]
    return payload


def _intake_cli_args(src: Path, out_path: Path, contract: Mapping[str, Any]) -> list[str]:
    args = ["intake", str(src), "--out-dir", str(out_path)]
    for flag, key in _SCALAR_CLI_FLAGS:
        val = contract.get(key)
        if val is not None:
            args.extend([flag, str(val)])
    for status in contract.get("exclude_statuses") or ():
        args.extend(["--exclude-status", str(status)])
    for col in contract.get("dedup_cols") or ():
        args.extend(["--dedup-col", str(col)])
    return args


def _run_intake(src: Path, out_path: Path, contract: Mapping[str, Any]) -> dict[str, Any]:
    lib = _get_ffi()
    if lib is not None:
        ptr = lib.ni_run_intake_json(
            str(src).encode("utf-8"),
            str(out_path).encode("utf-8"),
            json.dumps(dict(contract), ensure_ascii=False).encode("utf-8"),
        )
        return _check_native_ok(_consume_json(lib, ptr))
    if find_cli_path() is not None or _has_explicit_binary_override():
        return _run_cli(_intake_cli_args(src, out_path, contract))
    return _python_run_intake(src, out_path, contract)


def _verify_pack(out_path: Path) -> dict[str, Any]:
    lib = _get_ffi()
    if lib is not None:
        ptr = lib.ni_verify_pack_json(str(out_path).encode("utf-8"))
        return _consume_json(lib, ptr)
    if find_cli_path() is not None or _has_explicit_binary_override():
        return _run_cli(["verify-pack", str(out_path)])
    return _python_verify_pack(out_path)


def _all_currency_deltas_zero(conservation: Mapping[str, Any]) -> bool:
    currencies = conservation.get("currencies")
    if not isinstance(currencies, Mapping):
        return True
    for entry in currencies.values():
        if not isinstance(entry, Mapping):
            return False
        try:
            if Decimal(str(entry.get("delta", ""))) != Decimal(0):
                return False
        except InvalidOperation:
            return False
    return True


def _validate_staged_pack(
    out_path: Path,
    manifest: dict[str, Any],
    verify_report: dict[str, Any],
) -> StagedLevel0Source:
    if verify_report.get("ok") is not True:
        errors = verify_report.get("errors") or []
        detail = "; ".join(str(err) for err in errors) or "verify_pack returned ok=False"
        raise Level0Error("INTAKE_PACK_UNVERIFIED", f"{out_path}: {detail}")

    clean_csv_path = out_path / "clean.csv"
    quarantine_csv_path = out_path / "quarantine.csv"
    manifest_path = out_path / "manifest.json"
    dossier_path = out_path / "DOSSIER.md"
    for artifact in (clean_csv_path, quarantine_csv_path, manifest_path, dossier_path):
        if not artifact.is_file():
            raise Level0Error("INTAKE_PACK_UNVERIFIED", f"Missing staged pack artifact: {artifact}")

    missing_cols = manifest.get("missing_columns") or []
    if missing_cols:
        raise Level0Error("INTAKE_PACK_UNVERIFIED", f"Missing required columns: {missing_cols}")

    conservation = manifest.get("conservation")
    if not isinstance(conservation, dict):
        raise Level0Error("INTAKE_PACK_UNVERIFIED", "Staged pack manifest lacks conservation block.")

    raw_rows = int(conservation.get("raw_rows", -1))
    clean_rows = int(conservation.get("clean_rows", -1))
    quarantine_rows = int(conservation.get("quarantine_rows", -1))
    if (
        conservation.get("row_conservation_ok") is not True
        or min(raw_rows, clean_rows, quarantine_rows) < 0
        or clean_rows + quarantine_rows != raw_rows
    ):
        raise Level0Error(
            "INTAKE_PACK_UNVERIFIED",
            f"Row conservation failed: raw={raw_rows}, clean={clean_rows}, quarantine={quarantine_rows}",
        )

    all_conserved = conservation.get("all_currencies_conserved") is True
    if not all_conserved or not _all_currency_deltas_zero(conservation):
        raise Level0Error("INTAKE_PACK_UNVERIFIED", "Currency conservation failed in staged pack.")

    return StagedLevel0Source(
        clean_csv_path=clean_csv_path,
        quarantine_csv_path=quarantine_csv_path,
        manifest_path=manifest_path,
        dossier_path=dossier_path,
        verdict=str(manifest.get("verdict") or "NOT_EVALUABLE"),
        raw_rows=raw_rows,
        clean_rows=clean_rows,
        quarantine_rows=quarantine_rows,
        all_currencies_conserved=all_conserved,
        verified_ok=True,
        manifest=manifest,
    )


def stage_level0_source(
    path: str | Path,
    out_dir: str | Path,
    *,
    value_col: str | None = None,
    currency_col: str | None = None,
    case_col: str | None = None,
    status_col: str | None = None,
    exclude_statuses: Sequence[str] = (),
    dedup_cols: Sequence[str] = (),
    date_col: str | None = None,
    delimiter: str | None = None,
    number_format: str = "strict",
    date_format: str = "iso",
    sheet_name: str | None = None,
    header_row: int | None = None,
) -> StagedLevel0Source:
    """Stage a raw CSV or ``.xlsx`` export into a verified UTF-8 ``clean.csv`` bundle."""
    src = Path(path)
    out_path = Path(out_dir)
    contract: dict[str, Any] = {
        "value_col": value_col,
        "currency_col": currency_col,
        "case_col": case_col,
        "status_col": status_col,
        "exclude_statuses": [str(item) for item in exclude_statuses],
        "dedup_cols": [str(item) for item in dedup_cols],
        "date_col": date_col,
        "delimiter": delimiter,
        "number_format": number_format,
        "date_format": date_format,
        "sheet_name": sheet_name,
        "header_row": header_row,
    }
    manifest = _run_intake(src, out_path, contract)
    verify_report = _verify_pack(out_path)
    return _validate_staged_pack(out_path, manifest, verify_report)
