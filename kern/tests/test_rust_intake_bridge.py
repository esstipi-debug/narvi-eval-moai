"""Parity, profiling, recipe verification, and fallback tests for `src.rust_intake_bridge`."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest
from openpyxl import Workbook

from src.excel_hygiene import read_clean_table
from src.rust_intake_bridge import (
    find_cli_path,
    find_dll_path,
    is_rust_intake_available,
    profile_tabular_auto,
    profile_tabular_rust,
    read_xlsx_clean_rust,
    verify_recipe_rust,
)


def _assert_clean_table_equal(left, right) -> None:
    pd.testing.assert_frame_equal(left.frame, right.frame, check_dtype=False)
    for col in left.frame.columns:
        assert pd.api.types.is_numeric_dtype(left.frame[col]) == pd.api.types.is_numeric_dtype(
            right.frame[col]
        ), f"numeric dtype mismatch on column {col!r}: {left.frame[col].dtype} vs {right.frame[col].dtype}"
    assert left.dropped == right.dropped
    assert left.dropped_columns == right.dropped_columns
    assert left.filled == right.filled
    assert left.rows_in == right.rows_in
    assert left.clean == right.clean


def _canonical_json_bytes(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _build_signed_recipe(
    *,
    secret: bytes,
    schema_fingerprint: str,
    mapping: dict[str, str],
    tenant_id: str = "acme_chile",
    lesson_id: str = "lesson-01",
    created_at_utc: str = "2026-12-01T00:00:00Z",
    expires_at_utc: str = "2027-06-01T00:00:00Z",
    source_export_sha256: str | None = None,
    verified_by_seal: str | None = "seal-op-1",
) -> dict[str, object]:
    payload = {"mapping": dict(mapping)}
    content_sha = hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()
    export_sha = source_export_sha256 or ("a" * 64)
    material = _canonical_json_bytes(
        {
            "contract": "client-lesson/1",
            "tenant_id": tenant_id,
            "lesson_id": lesson_id,
            "scope": "export_schema",
            "schema_fingerprint": schema_fingerprint,
            "lesson_kind": "column_role_mapping",
            "content_sha256": content_sha,
            "trust_state": "VERIFIED_HUMAN",
            "source_export_sha256": export_sha,
            "created_at_utc": created_at_utc,
            "expires_at_utc": expires_at_utc,
            "verified_by_seal": verified_by_seal,
        }
    )
    sig = "ithildin-lesson-v1-" + hmac.new(secret, material, hashlib.sha256).hexdigest()
    return {
        "contract": "client-lesson/1",
        "tenant_id": tenant_id,
        "lesson_id": lesson_id,
        "scope": "export_schema",
        "schema_fingerprint": schema_fingerprint,
        "lesson_kind": "column_role_mapping",
        "rule_payload": payload,
        "trust_state": "VERIFIED_HUMAN",
        "status": "ACTIVE",
        "source_export_sha256": export_sha,
        "created_at_utc": created_at_utc,
        "expires_at_utc": expires_at_utc,
        "verified_by_seal": verified_by_seal,
        "content_sha256": content_sha,
        "hmac_signature": sig,
    }


def test_rust_intake_binary_is_discovered(monkeypatch, tmp_path: Path):
    for var in (
        "INTAKE_RS_DLL",
        "INTAKE_RS_CLI",
        "NARVI_INTAKE_DLL",
        "NARVI_INTAKE_CLI",
        "NARVI_INTAKE_FFI_PATH",
        "NARVI_INTAKE_CLI_PATH",
    ):
        monkeypatch.delenv(var, raising=False)

    if is_rust_intake_available():
        dll_path = find_dll_path()
        cli_path = find_cli_path()
        assert dll_path is not None and dll_path.name in (
            "intake_rs_ffi.dll",
            "libintake_rs_ffi.so",
            "libintake_rs_ffi.dylib",
        )
        assert cli_path is not None and cli_path.name in ("intake-rs.exe", "intake-rs")

    # Legacy NARVI_INTAKE_* fallback works when primary INTAKE_RS_* is unset
    legacy_dll = tmp_path / "legacy.dll"
    legacy_cli = tmp_path / "legacy.exe"
    legacy_dll.write_bytes(b"")
    legacy_cli.write_bytes(b"")
    monkeypatch.setenv("NARVI_INTAKE_DLL", str(legacy_dll))
    monkeypatch.setenv("NARVI_INTAKE_CLI", str(legacy_cli))
    assert find_dll_path() == legacy_dll
    assert find_cli_path() == legacy_cli

    # Primary INTAKE_RS_* takes precedence over legacy NARVI_INTAKE_*
    primary_dll = tmp_path / "primary.dll"
    primary_cli = tmp_path / "primary.exe"
    primary_dll.write_bytes(b"")
    primary_cli.write_bytes(b"")
    monkeypatch.setenv("INTAKE_RS_DLL", str(primary_dll))
    monkeypatch.setenv("INTAKE_RS_CLI", str(primary_cli))
    assert find_dll_path() == primary_dll
    assert find_cli_path() == primary_cli


@pytest.mark.skipif(
    not is_rust_intake_available(),
    reason="Optional native intake-rs binary not installed; pure-Python fallback verified",
)
def test_parity_merged_totals_unnamed_header_offset_and_named_sheet(tmp_path: Path):
    ruta = tmp_path / "ventas_compleja.xlsx"
    wb = Workbook()
    portada = wb.active
    assert portada is not None
    portada.title = "Portada"
    portada.append(["Reporte ERP"])

    ws = wb.create_sheet("Ventas")
    ws.append(["Reporte de Ventas 2026"])
    ws.append([])
    ws.append(["fecha", "sku", "cantidad", "precio", None, None])
    # Rows 4..6 (1-based): sku merged A4:A6 -> B4:B6
    ws.append(["2026-01-05", "SKU-1", 10, 3.5, None, 99])
    ws.append(["2026-01-06", None, 4, None, None, 100])
    ws.append(["2026-01-07", None, 6, 4.0, None, 101])
    ws.merge_cells("B4:B6")
    # Blank separator row
    ws.append([None, None, None, None, None, None])
    # Valid SKU containing "TOTAL" must survive
    ws.append(["2026-01-08", "TOTAL-500", 5, 2.0, None, 102])
    # Unmerged real blank in sku must stay NaN (not filled!)
    ws.append(["2026-01-09", None, 2, 1.5, None, 103])
    # Explicit Total General closing row
    ws.append(["", "Total General", 27, None, None, 505])
    wb.save(ruta)

    rust_named = read_clean_table(ruta, key_column="sku", sheet="Ventas", header_row=2, engine="rust")
    py_named = read_clean_table(ruta, key_column="sku", sheet="Ventas", header_row=2, engine="python")
    _assert_clean_table_equal(rust_named, py_named)

    assert list(rust_named.frame["sku"][:4]) == ["SKU-1", "SKU-1", "SKU-1", "TOTAL-500"]
    assert pd.isna(rust_named.frame["sku"].iloc[4])
    assert rust_named.filled == {"sku": 2}
    assert rust_named.dropped == {"fila_vacia": 1, "fila_de_total": 1}
    assert rust_named.dropped_columns == ("Unnamed: 4",)
    assert "Unnamed: 5" in rust_named.frame.columns
    assert rust_named.rows_in == 7
    assert rust_named.frame["cantidad"].sum() == 27

    # Integer sheet index >= 1 must resolve to the same worksheet
    rust_idx = read_clean_table(ruta, key_column="sku", sheet=1, header_row=2, engine="rust")
    _assert_clean_table_equal(rust_idx, py_named)


@pytest.mark.skipif(
    not is_rust_intake_available(),
    reason="Optional native intake-rs binary not installed; pure-Python fallback verified",
)
def test_parity_unlabeled_closing_sum_row(tmp_path: Path):
    ruta = tmp_path / "cierre_sin_etiqueta.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["fecha", "sku", "cantidad", "precio"])
    ws.append(["2026-01-05", "SKU-1", 10, 3.0])
    ws.append(["2026-01-06", "TOTAL-500", 5, 7.0])
    ws.append(["", None, 15, None])  # unlabeled closing-sum row (price blank, qty sums)
    wb.save(ruta)

    rust_res = read_clean_table(ruta, key_column="sku", engine="rust")
    py_res = read_clean_table(ruta, key_column="sku", engine="python")
    _assert_clean_table_equal(rust_res, py_res)

    assert list(rust_res.frame["sku"]) == ["SKU-1", "TOTAL-500"]
    assert rust_res.dropped == {"fila_vacia": 0, "fila_de_total": 1}

    # In auto mode, explicit numeric_columns=() falls back to Python so closing sum is kept
    auto_no_num = read_clean_table(ruta, key_column="sku", numeric_columns=(), engine="auto")
    py_no_num = read_clean_table(ruta, key_column="sku", numeric_columns=(), engine="python")
    _assert_clean_table_equal(auto_no_num, py_no_num)
    assert len(auto_no_num.frame) == 3


@pytest.mark.skipif(
    not is_rust_intake_available(),
    reason="Optional native intake-rs binary not installed; pure-Python fallback verified",
)
def test_parity_all_blank_and_leading_zero_columns(tmp_path: Path):
    ruta = tmp_path / "tipos.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["sku", "cantidad", "vacia"])
    ws.append(["00123", 10, None])
    ws.append(["00456", 20, None])
    wb.save(ruta)

    rust_res = read_clean_table(ruta, key_column="sku", engine="rust")
    py_res = read_clean_table(ruta, key_column="sku", engine="python")
    assert list(rust_res.frame["sku"]) == ["00123", "00456"]
    assert list(rust_res.frame["cantidad"]) == [10, 20]
    assert pd.api.types.is_numeric_dtype(rust_res.frame["cantidad"])
    assert rust_res.frame["vacia"].isna().all()
    assert py_res.frame["vacia"].isna().all()
    assert rust_res.dropped == py_res.dropped
    assert rust_res.rows_in == py_res.rows_in


@pytest.mark.skipif(
    not is_rust_intake_available(),
    reason="Optional native intake-rs binary not installed; pure-Python fallback verified",
)
def test_profile_tabular_rust_deterministic_and_bounded(tmp_path: Path):
    csv_path = tmp_path / "export_latam.csv"
    csv_path.write_bytes(
        (
            "\ufefffecha;sku;cantidad;nota\n"
            "2026-01-01;SKU-1;10;ok\n"
            "2026-01-02;SKU-2;20;=SUM(A1:A2)\n"
            "2026-01-03;SKU-3;30;normal\n"
            "2026-01-04;SKU-4;40;fila extra 4\n"
            "2026-01-05;SKU-5;50;fila extra 5\n"
        ).encode("utf-8")
    )

    p1 = profile_tabular_rust(csv_path)
    p2 = profile_tabular_rust(csv_path)

    assert p1["schema_fingerprint"] == p2["schema_fingerprint"]
    assert len(p1["schema_fingerprint"]) == 64
    assert p1["headers"] == ["fecha", "sku", "cantidad", "nota"]
    assert p1["delimiter"] == ";"
    assert p1["encoding"] == "utf-8"
    assert len(p1["sample_rows"]) <= 3
    assert p1["sample_rows"][1]["nota"].startswith("'")


@pytest.mark.skipif(
    not is_rust_intake_available(),
    reason="Optional native intake-rs binary not installed; pure-Python fallback verified",
)
def test_verify_recipe_rust_accepts_valid_hmac_and_rejects_drift(tmp_path: Path):
    csv_v1 = tmp_path / "v1.csv"
    csv_v1.write_text("fecha,sku,cantidad\n2026-01-05,SKU-1,10\n", encoding="utf-8")
    prof_v1 = profile_tabular_rust(csv_v1)
    fp_v1 = prof_v1["schema_fingerprint"]

    secret = "super-secret-narvi-test-key-32bytes"
    recipe = _build_signed_recipe(
        secret=secret.encode("utf-8"),
        schema_fingerprint=fp_v1,
        mapping={"date": "fecha", "product_id": "sku", "quantity": "cantidad"},
        source_export_sha256=prof_v1["input_sha256"],
    )

    now_epoch = int(datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc).timestamp())
    ok_res = verify_recipe_rust(recipe, secret, fp_v1, now_epoch=now_epoch)
    assert ok_res["ok"] is True

    csv_v2 = tmp_path / "v2.csv"
    csv_v2.write_text("fecha,sku,unidades\n2026-01-05,SKU-1,10\n", encoding="utf-8")
    fp_v2 = profile_tabular_rust(csv_v2)["schema_fingerprint"]
    assert fp_v2 != fp_v1

    drift_res = verify_recipe_rust(recipe, secret, fp_v2, now_epoch=now_epoch)
    assert drift_res["ok"] is False
    assert drift_res["code"] == "INVALIDATED_SCHEMA_DRIFT"

    tampered = dict(recipe)
    tampered["hmac_signature"] = "ithildin-lesson-v1-" + ("0" * 64)
    tamper_res = verify_recipe_rust(tampered, secret, fp_v1, now_epoch=now_epoch)
    assert tamper_res["ok"] is False
    assert tamper_res["code"] == "HMAC_TAMPERED"


def test_missing_dll_and_cli_fallback_and_explicit_rust_error(tmp_path: Path, monkeypatch):
    ruta = tmp_path / "datos.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["fecha", "sku", "cantidad"])
    ws.append(["2026-01-05", "SKU-1", 10])
    ws.append(["", "TOTAL", 10])
    wb.save(ruta)

    monkeypatch.setenv("INTAKE_RS_DLL", str(tmp_path / "missing_intake.dll"))
    monkeypatch.setenv("INTAKE_RS_CLI", str(tmp_path / "missing_intake.exe"))

    assert is_rust_intake_available() is False

    # engine='auto' must fall back gracefully to Python/openpyxl
    auto_res = read_clean_table(ruta, key_column="sku", engine="auto")
    assert list(auto_res.frame["sku"]) == ["SKU-1"]
    assert auto_res.dropped == {"fila_vacia": 0, "fila_de_total": 1}

    with pytest.raises(RuntimeError):
        read_clean_table(ruta, key_column="sku", engine="rust")

    with pytest.raises(RuntimeError):
        read_xlsx_clean_rust(ruta, key_column="sku")

    with pytest.raises(RuntimeError):
        profile_tabular_rust(ruta)

    with pytest.raises(RuntimeError):
        verify_recipe_rust({}, "secret-key-at-least-16b", "0" * 64)


@pytest.mark.skipif(
    not is_rust_intake_available(),
    reason="Optional native intake-rs binary not installed; pure-Python fallback verified",
)
def test_cli_fallback_when_only_dll_is_missing(tmp_path: Path, monkeypatch):
    ruta = tmp_path / "cli_only.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["fecha", "sku", "cantidad"])
    ws.append(["2026-01-05", "SKU-1", 10])
    ws.append(["2026-01-06", None, 5])
    ws.merge_cells("B2:B3")
    wb.save(ruta)

    monkeypatch.setenv("INTAKE_RS_DLL", str(tmp_path / "missing_intake.dll"))
    assert is_rust_intake_available() is True

    cli_res = read_clean_table(ruta, key_column="sku", engine="rust")
    assert list(cli_res.frame["sku"]) == ["SKU-1", "SKU-1"]
    assert cli_res.filled == {"sku": 1}

    prof = profile_tabular_rust(ruta)
    assert prof["headers"] == ["fecha", "sku", "cantidad"]
    assert len(prof["sample_rows"]) <= 3

    secret = "super-secret-narvi-test-key-32bytes"
    recipe = _build_signed_recipe(
        secret=secret.encode("utf-8"),
        schema_fingerprint=prof["schema_fingerprint"],
        mapping={"date": "fecha", "product_id": "sku", "quantity": "cantidad"},
        source_export_sha256=prof["input_sha256"],
    )
    now_epoch = int(datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc).timestamp())
    assert verify_recipe_rust(recipe, secret, prof["schema_fingerprint"], now_epoch=now_epoch)["ok"] is True
    drift = verify_recipe_rust(recipe, secret, "f" * 64, now_epoch=now_epoch)
    assert drift["ok"] is False
    assert drift["code"] == "INVALIDATED_SCHEMA_DRIFT"


def test_auto_fallback_on_xlsm_and_env_engine_override(tmp_path: Path, monkeypatch):
    xlsm = tmp_path / "macro_book.xlsm"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["fecha", "sku", "cantidad"])
    ws.append(["2026-01-05", "SKU-1", 10])
    ws.append(["", "TOTAL", 10])
    wb.save(xlsm)

    # .xlsm falls back cleanly to Python in engine='auto'
    auto_res = read_clean_table(xlsm, key_column="sku", engine="auto")
    assert list(auto_res.frame["sku"]) == ["SKU-1"]
    assert auto_res.dropped["fila_de_total"] == 1

    # KERN_EXCEL_ENGINE=rust forces Rust when engine='auto'
    monkeypatch.setenv("KERN_EXCEL_ENGINE", "rust")
    monkeypatch.setenv("INTAKE_RS_DLL", str(tmp_path / "missing.dll"))
    monkeypatch.setenv("INTAKE_RS_CLI", str(tmp_path / "missing.exe"))
    with pytest.raises(RuntimeError):
        read_clean_table(xlsm, key_column="sku")

    # KERN_EXCEL_ENGINE=python forces Python even on .xlsx
    monkeypatch.setenv("KERN_EXCEL_ENGINE", "python")
    xlsx = tmp_path / "normal.xlsx"
    wb.save(xlsx)
    py_via_env = read_clean_table(xlsx, key_column="sku")
    assert list(py_via_env.frame["sku"]) == ["SKU-1"]

    with pytest.raises(ValueError):
        read_clean_table(xlsx, key_column="sku", engine="bogus")


def test_profile_tabular_auto_pure_python_fallback(tmp_path: Path, monkeypatch):
    csv_path = tmp_path / "fallback.csv"
    csv_path.write_bytes(
        (
            "\ufefffecha;sku;cantidad;nota\n"
            "2026-01-01;SKU-1;10;ok\n"
            "2026-01-02;SKU-2;20;=SUM(A1:A2)\n"
            "2026-01-03;SKU-3;30;normal\n"
            "2026-01-04;SKU-4;40;extra\n"
        ).encode("utf-8")
    )
    monkeypatch.setenv("INTAKE_RS_DLL", str(tmp_path / "missing.dll"))
    monkeypatch.setenv("INTAKE_RS_CLI", str(tmp_path / "missing.exe"))
    assert is_rust_intake_available() is False
    prof = profile_tabular_auto(csv_path)
    assert prof["headers"] == ["fecha", "sku", "cantidad", "nota"]
    assert prof["delimiter"] == ";"
    assert prof["had_utf8_bom"] is True
    assert prof["row_count"] == 4
    assert len(prof["sample_rows"]) == 3
    assert prof["sample_rows"][1]["nota"].startswith("'")
    assert prof["injection_detected"] is True
