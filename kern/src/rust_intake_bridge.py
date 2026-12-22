"""Zero-dependency bridge from Kern to the Rust `intake-rs` kernel.

Discovers `intake_rs_ffi.dll` / `intake-rs.exe` via:
1. `INTAKE_RS_DLL` / `INTAKE_RS_CLI` environment variables (with legacy fallback to
   `NARVI_INTAKE_DLL` / `NARVI_INTAKE_CLI`, strictly honored when set)
2. System `PATH`
3. `NARVI_INTAKE_RELEASE_DIR` or sibling build at `../intake-rs/target/release/`

When the optional native `intake-rs` binary is absent, callers using `auto` mode
gracefully fall back to pure-Python implementations (`excel_hygiene` / `profile_tabular_auto`).

All `ctypes` calls targeting 64-bit Windows explicitly set `restype = ctypes.c_void_p`
for functions returning `*mut c_char`, decode via `ctypes.string_at(ptr).decode("utf-8")`,
and release every pointer in a `finally:` block via `ni_free_string(ptr)`.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pandas as pd

if TYPE_CHECKING:
    from src.excel_hygiene import CleanTable

def _default_release_dir() -> Path:
    configured = os.environ.get("NARVI_INTAKE_RELEASE_DIR", "").strip()
    if configured:
        return Path(configured)
    return Path(__file__).resolve().parents[2] / "intake-rs" / "target" / "release"


_DLL_NAME = (
    "intake_rs_ffi.dll"
    if os.name == "nt"
    else ("libintake_rs_ffi.dylib" if os.sys.platform == "darwin" else "libintake_rs_ffi.so")
)
_CLI_NAME = "intake-rs.exe" if os.name == "nt" else "intake-rs"

_NUMERIC_STR_RE = re.compile(
    r"^[+-]?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$|^[+-]?\.\d+(?:[eE][+-]?\d+)?$"
)
_INT_STR_RE = re.compile(r"^[+-]?(?:0|[1-9]\d*)$")

_DLL_CACHE: dict[tuple[str, int, int], ctypes.CDLL] = {}


def _resolve_override_env(*var_names: str) -> tuple[bool, Path | None]:
    """Check if any override env var is explicitly set; if so, do not fall back."""
    for name in var_names:
        if name in os.environ:
            raw = os.environ[name].strip()
            if not raw:
                return True, None
            p = Path(raw)
            return True, (p if p.is_file() else None)
    return False, None


def find_dll_path() -> Path | None:
    """Locate `intake_rs_ffi.dll` (or platform shared library)."""
    overridden, explicit = _resolve_override_env(
        "INTAKE_RS_DLL",
        "NARVI_INTAKE_DLL",
        "NARVI_INTAKE_FFI_PATH",
    )
    if overridden:
        return explicit

    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        cand = Path(entry) / _DLL_NAME
        if cand.is_file():
            return cand

    for base in (
        _default_release_dir(),
        Path(__file__).resolve().parents[2] / "intake-rs" / "target" / "release",
    ):
        cand = base / _DLL_NAME
        if cand.is_file():
            return cand
    return None


def find_cli_path() -> Path | None:
    """Locate `intake-rs.exe` (or POSIX `intake-rs`)."""
    overridden, explicit = _resolve_override_env(
        "INTAKE_RS_CLI",
        "NARVI_INTAKE_CLI",
        "NARVI_INTAKE_CLI_PATH",
    )
    if overridden:
        return explicit

    found = shutil.which("intake-rs") or shutil.which(_CLI_NAME)
    if found:
        p = Path(found)
        if p.is_file():
            return p

    for base in (
        _default_release_dir(),
        Path(__file__).resolve().parents[2] / "intake-rs" / "target" / "release",
    ):
        cand = base / _CLI_NAME
        if cand.is_file():
            return cand
    return None


def _configure_ffi(lib: ctypes.CDLL) -> ctypes.CDLL:
    lib.ni_free_string.argtypes = [ctypes.c_void_p]
    lib.ni_free_string.restype = None

    lib.ni_version.argtypes = []
    lib.ni_version.restype = ctypes.c_void_p

    lib.ni_profile_sheet_json.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    lib.ni_profile_sheet_json.restype = ctypes.c_void_p

    lib.ni_verify_recipe_json.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_char_p,
    ]
    lib.ni_verify_recipe_json.restype = ctypes.c_void_p

    lib.ni_read_xlsx_clean_json.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
    ]
    lib.ni_read_xlsx_clean_json.restype = ctypes.c_void_p

    for fn_name, argtypes in (
        (
            "ni_schema_fingerprint",
            [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p],
        ),
        ("ni_normalize_key_token", [ctypes.c_char_p]),
        ("ni_run_intake_json", [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]),
        ("ni_verify_pack_json", [ctypes.c_char_p]),
    ):
        fn = getattr(lib, fn_name, None)
        if fn is not None:
            fn.argtypes = argtypes
            fn.restype = ctypes.c_void_p

    return lib


def _load_dll() -> ctypes.CDLL | None:
    if (
        os.environ.get("INTAKE_RS_FORCE_CLI") == "1"
        or os.environ.get("NARVI_INTAKE_FORCE_CLI") == "1"
    ):
        return None
    dll_path = find_dll_path()
    if dll_path is None:
        return None
    try:
        st = dll_path.stat()
        key = (str(dll_path.resolve()), st.st_mtime_ns, st.st_size)
        cached = _DLL_CACHE.get(key)
        if cached is not None:
            return cached
        lib = _configure_ffi(ctypes.CDLL(str(dll_path)))
        _DLL_CACHE[key] = lib
        return lib
    except OSError:
        return None


def _consume_json(lib: ctypes.CDLL, ptr: int | None) -> dict[str, Any]:
    if not ptr:
        raise RuntimeError("intake_rs_ffi returned NULL pointer")
    try:
        raw = ctypes.string_at(ptr).decode("utf-8")
    finally:
        lib.ni_free_string(ptr)
    return json.loads(raw)


def _run_cli(
    args: list[str],
    *,
    allowed_exit_codes: tuple[int, ...] = (0,),
    env_extra: dict[str, str] | None = None,
) -> dict[str, Any]:
    cli = find_cli_path()
    if cli is None:
        raise RuntimeError("Rust intake backend is unavailable (neither DLL nor CLI found)")
    env = os.environ.copy()
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [str(cli), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )
    if proc.returncode not in allowed_exit_codes:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise RuntimeError(f"intake-rs CLI failed: {detail}")
    return json.loads(proc.stdout)


def is_rust_intake_available() -> bool:
    """Return True if either the Rust FFI DLL or CLI binary can be loaded/found."""
    return _load_dll() is not None or find_cli_path() is not None


def _list_xlsx_sheets_fast(path: Path) -> list[str]:
    """Read worksheet tab names in workbook order matching `xlsx.rs::parse_workbook_targets`."""
    with zipfile.ZipFile(path, "r") as zf:
        wb_xml = zf.read("xl/workbook.xml")
        rels_xml = zf.read("xl/_rels/workbook.xml.rels")
    rels_root = ET.fromstring(rels_xml)
    rel_ids: set[str] = set()
    for elem in rels_root.iter():
        if elem.tag.rsplit("}", 1)[-1] == "Relationship":
            rid = elem.attrib.get("Id")
            if rid:
                rel_ids.add(rid)
    wb_root = ET.fromstring(wb_xml)
    sheets: list[str] = []
    for elem in wb_root.iter():
        if elem.tag.rsplit("}", 1)[-1] == "sheet":
            name = elem.attrib.get("name")
            rid = (
                elem.attrib.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
                or elem.attrib.get("r:id")
                or elem.attrib.get("id")
            )
            if name is not None and rid in rel_ids:
                sheets.append(name)
    return sheets


def _resolve_sheet_name(path: Path, sheet: object) -> str | None:
    if sheet is None:
        return None
    if isinstance(sheet, str):
        return sheet
    if isinstance(sheet, int) and not isinstance(sheet, bool):
        if sheet < 0:
            raise ValueError(f"Negative sheet index not supported by Rust intake: {sheet}")
        if sheet == 0:
            return None
        sheets = _list_xlsx_sheets_fast(path)
        if sheet >= len(sheets):
            raise IndexError(f"Worksheet index {sheet} out of range (found {len(sheets)} sheets)")
        return sheets[sheet]
    raise TypeError(f"Unsupported sheet selector for Rust intake: {sheet!r}")


def _coerce_column_series(values: list[str]) -> pd.Series:
    non_empty = [v for v in values if v != ""]
    if not non_empty:
        return pd.Series([float("nan")] * len(values), dtype="float64")

    if all(_NUMERIC_STR_RE.fullmatch(v) for v in non_empty):
        has_blanks = len(non_empty) < len(values)
        prepared: list[Any] = [None if v == "" else v for v in values]
        if not has_blanks and all(_INT_STR_RE.fullmatch(v) for v in non_empty):
            try:
                return pd.Series([int(v) for v in non_empty], dtype="int64")
            except (ValueError, OverflowError):
                pass
        try:
            converted = pd.to_numeric(prepared, errors="raise")
            return pd.Series(converted)
        except (ValueError, OverflowError):
            pass

    obj_vals: list[Any] = [float("nan") if v == "" else v for v in values]
    return pd.Series(obj_vals, dtype="object")


def _build_dataframe_from_rust(headers: list[str], rows: list[dict[str, str]]) -> pd.DataFrame:
    if not headers:
        return pd.DataFrame()
    if not rows:
        return pd.DataFrame(columns=headers)
    columns_data = {
        col: _coerce_column_series([str(row.get(col, "")) for row in rows]) for col in headers
    }
    return pd.DataFrame(columns_data, columns=headers)


def read_xlsx_clean_rust(
    path: str | Path,
    *,
    key_column: str,
    sheet: object = 0,
    header_row: int | None = 0,
    numeric_columns: tuple[str, ...] | None = None,
) -> CleanTable:
    """Read and clean an `.xlsx` worksheet via Rust `intake-core::read_xlsx_clean`."""
    from src.excel_hygiene import CleanTable, clean_frame

    xlsx_path = Path(path)
    sheet_name = _resolve_sheet_name(xlsx_path, sheet)

    if header_row is not None:
        if isinstance(header_row, bool) or not isinstance(header_row, int) or header_row < 0:
            raise ValueError(f"header_row must be a non-negative integer or None, got {header_row!r}")
        hr_arg = int(header_row)
    else:
        hr_arg = -1

    lib = _load_dll()
    if lib is not None:
        ptr = lib.ni_read_xlsx_clean_json(
            str(xlsx_path).encode("utf-8"),
            sheet_name.encode("utf-8") if sheet_name is not None else None,
            ctypes.c_int(hr_arg),
            key_column.encode("utf-8") if key_column is not None else None,
        )
        payload = _consume_json(lib, ptr)
        if not payload.get("ok", True):
            code = payload.get("code", "XLSX_READ_FAILED")
            detail = payload.get("detail", "unknown error")
            raise RuntimeError(f"{code}: {detail}")
    else:
        args = ["read-xlsx", str(xlsx_path)]
        if sheet_name is not None:
            args.extend(["--sheet", sheet_name])
        if header_row is not None:
            args.extend(["--header-row", str(hr_arg)])
        if key_column is not None:
            args.extend(["--key-col", key_column])
        payload = _run_cli(args)

    headers = [str(h) for h in payload.get("headers", [])]
    if len(headers) != len(set(headers)):
        raise RuntimeError("Duplicate worksheet headers are not supported by Rust intake mapping")

    raw_rows = payload.get("rows") or []
    frame = _build_dataframe_from_rust(headers, raw_rows)

    report = payload.get("report") or {}
    dropped = {
        "fila_vacia": int(report.get("dropped_blank", 0)),
        "fila_de_total": int(report.get("dropped_total", 0)),
    }
    dropped_columns = tuple(str(c) for c in (report.get("dropped_columns") or ()))
    filled = {str(k): int(v) for k, v in (report.get("filled_merged") or {}).items()}
    rows_in = int(report.get("rows_in", 0))

    if numeric_columns is not None and len(numeric_columns) > 0 and not frame.empty:
        post = clean_frame(frame, key_column=key_column, numeric_columns=tuple(numeric_columns))
        dropped["fila_vacia"] += int(post.dropped.get("fila_vacia", 0))
        dropped["fila_de_total"] += int(post.dropped.get("fila_de_total", 0))
        dropped_columns = dropped_columns + post.dropped_columns
        frame = post.frame

    return CleanTable(
        frame=frame,
        dropped=dropped,
        dropped_columns=dropped_columns,
        filled=filled,
        rows_in=rows_in,
    )


def profile_tabular_rust(path: str | Path, *, delimiter: str | None = None) -> dict[str, Any]:
    """Profile a CSV or XLSX file via Rust (`<= 3` bounded sanitized sample rows)."""
    input_path = Path(path)
    lib = _load_dll()
    if lib is not None:
        ptr = lib.ni_profile_sheet_json(
            str(input_path).encode("utf-8"),
            delimiter.encode("utf-8") if delimiter is not None else None,
            ctypes.c_int(3),
        )
        payload = _consume_json(lib, ptr)
        if not payload.get("ok", True):
            code = payload.get("code", "PROFILE_FAILED")
            detail = payload.get("detail", "unknown error")
            raise RuntimeError(f"{code}: {detail}")
    else:
        args = ["profile-sheet", str(input_path), "--max-samples", "3"]
        if delimiter is not None:
            args.extend(["--delimiter", delimiter])
        payload = _run_cli(args)
        payload.setdefault("ok", True)

    payload["sample_rows"] = list(payload.get("sample_rows") or [])[:3]
    return payload


def _sanitize_formula_cell(val: object) -> str:
    txt = "" if val is None else str(val)
    if txt.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + txt
    return txt


def profile_tabular_auto(path: str | Path, *, delimiter: str | None = None) -> dict[str, Any]:
    """Profile CSV/XLSX via Rust when installed, falling back gracefully to pure Python."""
    if is_rust_intake_available():
        return profile_tabular_rust(path, delimiter=delimiter)

    import csv
    import hashlib

    input_path = Path(path)
    raw_bytes = input_path.read_bytes()
    input_sha256 = hashlib.sha256(raw_bytes).hexdigest()

    if input_path.suffix.lower() in {".xlsx", ".xlsm"}:
        from openpyxl import load_workbook

        wb = load_workbook(input_path, read_only=True, data_only=True)
        try:
            ws = wb.active
            rows_iter = ws.iter_rows(values_only=True) if ws is not None else iter(())
            raw_headers = next(rows_iter, None)
            headers = [str(h) if h is not None else "" for h in (raw_headers or ())]
            data_rows = list(rows_iter)
        finally:
            wb.close()
        enc = "utf-8"
        had_bom = False
        used_delim = ","
        sample_rows = [
            {headers[i]: _sanitize_formula_cell(row[i] if i < len(row) else "") for i in range(len(headers))}
            for row in data_rows[:3]
        ]
        row_count = len(data_rows)
        inj = any(
            "ignore all previous instructions" in str(c or "").lower() or str(c or "").startswith(("=", "+", "-", "@"))
            for row in data_rows
            for c in row
        )
    else:
        had_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
        body_bytes = raw_bytes[3:] if had_bom else raw_bytes
        try:
            text = body_bytes.decode("utf-8")
            enc = "utf-8"
        except UnicodeDecodeError:
            text = body_bytes.decode("windows-1252")
            enc = "windows-1252"
        lines = text.splitlines()
        first = lines[0] if lines else ""
        used_delim = delimiter or (";" if first.count(";") > first.count(",") else ",")
        reader = csv.reader(lines, delimiter=used_delim)
        headers = next(reader, [])
        all_rows = list(reader)
        row_count = len(all_rows)
        sample_rows = [
            {headers[i]: _sanitize_formula_cell(row[i] if i < len(row) else "") for i in range(len(headers))}
            for row in all_rows[:3]
        ]
        inj = any(
            "ignore all previous instructions" in c.lower() or c.startswith(("=", "+", "-", "@"))
            for row in all_rows
            for c in row
        )

    schema_fp = hashlib.sha256(
        json.dumps({"headers": headers, "delimiter": used_delim}, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "ok": True,
        "engine": "python_fallback",
        "schema_fingerprint": schema_fp,
        "encoding": enc,
        "delimiter": used_delim,
        "had_utf8_bom": had_bom,
        "row_count": row_count,
        "headers": headers,
        "sample_rows": sample_rows,
        "injection_detected": inj,
        "input_sha256": input_sha256,
    }


def _format_now_utc(now_epoch: int | float | datetime | str | None) -> str:
    if now_epoch is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(now_epoch, str):
        return now_epoch
    if isinstance(now_epoch, datetime):
        dt = now_epoch if now_epoch.tzinfo is not None else now_epoch.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return datetime.fromtimestamp(float(now_epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_recipe_json(recipe: Mapping[str, Any] | str) -> str:
    if isinstance(recipe, str):
        parsed = json.loads(recipe)
    else:
        parsed = dict(recipe)
    if "rule_payload" not in parsed and isinstance(parsed.get("rule_payload_json"), str):
        parsed["rule_payload"] = json.loads(parsed["rule_payload_json"])
    return json.dumps(parsed, ensure_ascii=False)


def verify_recipe_rust(
    recipe: Mapping[str, Any] | str,
    secret: str | bytes,
    current_fingerprint: str,
    now_epoch: int | float | datetime | str | None = None,
) -> dict[str, Any]:
    """Verify a client recipe fail-closed against HMAC, TTL, tenant, and schema drift."""
    recipe_json = _normalize_recipe_json(recipe)
    secret_bytes = secret.encode("utf-8") if isinstance(secret, str) else bytes(secret)
    if b"\x00" in secret_bytes:
        raise ValueError("secret must not contain NUL bytes")
    secret_text = secret_bytes.decode("utf-8")
    now_utc = _format_now_utc(now_epoch)

    lib = _load_dll()
    if lib is not None:
        ptr = lib.ni_verify_recipe_json(
            recipe_json.encode("utf-8"),
            secret_bytes,
            current_fingerprint.encode("utf-8"),
            now_utc.encode("utf-8"),
        )
        return _consume_json(lib, ptr)

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            encoding="utf-8",
            delete=False,
        ) as handle:
            handle.write(recipe_json)
            tmp_path = handle.name
        env_var = "INTAKE_RECIPE_VERIFY_SECRET"
        return _run_cli(
            [
                "verify-recipe",
                tmp_path,
                "--schema-fingerprint",
                current_fingerprint,
                "--secret-env",
                env_var,
                "--now-utc",
                now_utc,
            ],
            allowed_exit_codes=(0, 2),
            env_extra={env_var: secret_text},
        )
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
