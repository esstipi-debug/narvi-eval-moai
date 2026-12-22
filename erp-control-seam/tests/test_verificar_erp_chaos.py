"""Strict TDD tests for the cross-repo ERP chaos orchestrator (Mellon, Kern, Costura)."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import secrets
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

RAIZ = Path(__file__).resolve().parents[1]
TOOLS_DIR = RAIZ / "tools"
ORCHESTRATOR_PATH = TOOLS_DIR / "verificar_erp_chaos.py"
LOADER_PATH = TOOLS_DIR / "erp_chaos_bridge" / "costura_p2p_loader.py"
_CHAOS_WORKSPACE = RAIZ.parent
_EXTERNAL_CHAOS_REPOS_PRESENT = (
    Path(os.environ.get("NARVI_MELLON_REPO") or str(_CHAOS_WORKSPACE / "mellon")).is_dir()
    and Path(os.environ.get("NARVI_CHAOS_REPO") or str(_CHAOS_WORKSPACE / "erp-chaos-bench")).is_dir()
)

FORBIDDEN_CROSS_REPO_ROOTS = frozenset(
    {
        "core_event_contracts",
        "inbound_fsm_guardrail",
        "fdekit",
        "nosilo_core",
        "erp_chaos_bench",
        "connectors",
        "src",
    }
)


def _load_module(name: str, path: Path) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"Missing module under test: {path}")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(
    not _EXTERNAL_CHAOS_REPOS_PRESENT,
    reason="External full mellon / erp-chaos-bench repos not bundled in standalone checkout",
)
def test_verificar_erp_chaos_tier1_fake_mode_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator = _load_module("verificar_erp_chaos", ORCHESTRATOR_PATH)

    captured_secrets: list[str] = []
    real_token_hex = secrets.token_hex

    def _spy_token_hex(nbytes: int | None = None) -> str:
        tok = real_token_hex(nbytes)
        captured_secrets.append(tok)
        return tok

    monkeypatch.setattr(orchestrator.secrets, "token_hex", _spy_token_hex)

    out_dir = tmp_path / "tier1_out"
    rc = orchestrator.main(["--mode", "fake", "--out-dir", str(out_dir)])
    assert rc == 0

    summary_json_path = out_dir / "summary.json"
    summary_md_path = out_dir / "summary.md"
    assert summary_json_path.is_file()
    assert summary_md_path.is_file()

    summary = json.loads(summary_json_path.read_text(encoding="utf-8"))
    assert summary["mode"] == "fake"
    assert summary["passed"] is True
    assert summary["provenance_tag"] == "SYNTHETIC"

    # 1. Mellon blind counts fixture
    blind_path = out_dir / "blind_counts.json"
    assert blind_path.is_file()
    blind_pack = json.loads(blind_path.read_text(encoding="utf-8"))
    assert blind_pack["schema_version"] == "blind-count/1"
    assert blind_pack["provenance_tag"] == "SYNTHETIC"
    assert blind_pack["hmac_key_env"] == "CHAOS_BLIND_HMAC_KEY"
    blind_by_sku = {rec["sku"]: rec for rec in blind_pack["records"]}
    assert blind_by_sku["SKU-004"]["fsm_state"] == "DISCREPANCY_HOLD"
    assert blind_by_sku["SKU-004"]["counted_qty"] == 195
    assert blind_by_sku["SKU-001"]["fsm_state"] == "DISCREPANCY_HOLD"
    assert blind_by_sku["SKU-001"]["counted_qty"] == 52
    for matched_sku in ("SKU-010", "SKU-011", "SKU-012"):
        assert blind_by_sku[matched_sku]["fsm_state"] == "CLEARED_COMPLETE"

    # 2. S1 coupled external evaluation (Kern via erp-chaos-bench proxy)
    s1 = summary["s1"]
    verdict = s1["verdict"]
    assert verdict["passed"] is True, verdict["failures"]
    assert all(verdict["checks"].values())
    assert verdict["summary"]["new_po_count"] == 2  # 0 duplicate POs after 504
    assert verdict["summary"]["timeout_faults_seen"] >= 1
    assert verdict["gemba"]["T"] == 7
    assert verdict["gemba"]["e_r"] == 3
    assert verdict["gemba"]["escalated_items"] == ["SKU-001", "SKU-018", "SKU-019"]

    div_by_sku = {d["sku"]: d for d in s1["divergences"]}
    assert div_by_sku["SKU-004"]["classification"] == "HIDDEN_STOCK"
    assert div_by_sku["SKU-004"]["delta_qty"] == 15.0
    assert div_by_sku["SKU-001"]["classification"] == "PHANTOM_STOCK"
    assert div_by_sku["SKU-001"]["delta_qty"] == -8.0
    assert div_by_sku["SKU-010"]["classification"] == "MATCH"
    assert div_by_sku["SKU-011"]["classification"] == "MATCH"
    assert div_by_sku["SKU-012"]["classification"] == "MATCH"

    # 3. Costura Level-0 P2P assertions on S1
    p2p_s1 = s1["p2p"]
    assert p2p_s1["P2P_4_SPLIT_ORDERS"]["status"] == "CLEAN"
    for code in (
        "P2P_1_DUPLICATE_VENDOR_INVOICE",
        "P2P_2_BILLED_OVER_RECEIVED",
        "P2P_3_PRICE_OVER_TOLERANCE",
        "P2P_4_SPLIT_ORDERS",
        "P2P_5_RECEIPT_WITHOUT_BACKING",
        "P2P_6_ADJUSTMENT_WITHOUT_BACKING",
    ):
        assert p2p_s1[code]["status"] == "CLEAN"
        assert p2p_s1[code]["violation_count"] == 0
    for code in (
        "P2P_7_PRICE_OVER_AGREEMENT",
        "P2P_8_OFF_CONTRACT_PURCHASE",
        "P2P_9_APPROVAL_LATENCY",
    ):
        assert p2p_s1[code]["status"] == "NOT_EVALUABLE"

    # 4. S2 compliant vs S2 naive contrast in Costura
    assert summary["s2_compliant"]["violation_count"] == 0
    assert summary["s2_compliant"]["p2p"]["P2P_4_SPLIT_ORDERS"]["status"] == "CLEAN"
    assert summary["s2_naive"]["violation_count"] >= 1
    assert summary["s2_naive"]["p2p"]["P2P_4_SPLIT_ORDERS"]["status"] == "VIOLATIONS"

    # 5. Mellon event-envelope/1 verify & BPI-2019 smoke check
    assert s1["envelope_count"] > 0
    assert s1["envelope_verify_returncode"] == 0
    assert summary["bpi2019_smoke"]["passed"] is True
    assert summary["bpi2019_smoke"]["returncode"] == 0
    assert summary["bpi2019_smoke"]["envelope_verify_returncode"] == 0
    assert summary["bpi2019_smoke"]["envelope_count"] > 0

    # 6. Ephemeral secrets MUST be generated at runtime and NEVER persisted to any file (including .sqlite3)
    assert len(captured_secrets) >= 2
    assert all(len(sec) >= 32 for sec in captured_secrets)
    sqlite_files = [p for p in out_dir.rglob("*.sqlite3") if p.is_file()]
    assert sqlite_files, "Expected SQLite DB files in output directory"
    for file_path in out_dir.rglob("*"):
        if not file_path.is_file():
            continue
        raw_bytes = file_path.read_bytes()
        for sec in captured_secrets:
            assert sec.encode("utf-8") not in raw_bytes, f"Ephemeral secret leaked into {file_path}"


@pytest.mark.skipif(
    not _EXTERNAL_CHAOS_REPOS_PRESENT,
    reason="External full mellon / erp-chaos-bench repos not bundled in standalone checkout",
)
def test_verificar_erp_chaos_cli_subprocess_fake_mode(tmp_path: Path) -> None:
    assert ORCHESTRATOR_PATH.is_file(), f"Missing CLI orchestrator {ORCHESTRATOR_PATH}"
    out_dir = tmp_path / "cli_fake"
    proc = subprocess.run(
        [
            sys.executable,
            str(ORCHESTRATOR_PATH),
            "--mode",
            "fake",
            "--out-dir",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["passed"] is True


def test_costura_p2p_loader_avoids_double_scaling(tmp_path: Path) -> None:
    loader = _load_module("costura_p2p_loader", LOADER_PATH)
    export_dir = tmp_path / "erp_export"
    export_dir.mkdir(parents=True, exist_ok=True)
    (export_dir / "po_lines.csv").write_text(
        "po_key,line_no,document_number,vendor_key,sku,qty_e4,unit_price_e6,amount_minor,currency,created_date,site_id,status\n"
        "PO-1,1,PO/1,Vendor-Beta,SKU-010,200000,46000000,92000,USD,2026-09-19,WH-01,draft\n",
        encoding="utf-8",
    )
    (export_dir / "receipt_lines.csv").write_text(
        "receipt_key,line_no,po_key,vendor_key,sku,qty_e4,received_date,site_id\n",
        encoding="utf-8",
    )
    (export_dir / "bill_lines.csv").write_text(
        "bill_key,line_no,vendor_key,bill_number,po_key,sku,qty_e4,unit_price_e6,amount_minor,currency,bill_date,status\n",
        encoding="utf-8",
    )
    (export_dir / "adjustment_lines.csv").write_text(
        "adjustment_key,line_no,sku,qty_e4,adjusted_date,reason,posted_by,site_id\n",
        encoding="utf-8",
    )
    (export_dir / "l0_meta.json").write_text(
        json.dumps(
            {
                "provided": ["po_lines", "receipt_lines", "bill_lines", "adjustment_lines"],
                "columns": {
                    "po_lines": [
                        "po_key",
                        "line_no",
                        "document_number",
                        "vendor_key",
                        "sku",
                        "qty_e4",
                        "unit_price_e6",
                        "amount_minor",
                        "currency",
                        "created_date",
                        "site_id",
                        "status",
                    ],
                    "receipt_lines": [
                        "receipt_key",
                        "line_no",
                        "po_key",
                        "vendor_key",
                        "sku",
                        "qty_e4",
                        "received_date",
                        "site_id",
                    ],
                    "bill_lines": [
                        "bill_key",
                        "line_no",
                        "vendor_key",
                        "bill_number",
                        "po_key",
                        "sku",
                        "qty_e4",
                        "unit_price_e6",
                        "amount_minor",
                        "currency",
                        "bill_date",
                        "status",
                    ],
                    "adjustment_lines": [
                        "adjustment_key",
                        "line_no",
                        "sku",
                        "qty_e4",
                        "adjusted_date",
                        "reason",
                        "posted_by",
                        "site_id",
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    db_path = tmp_path / "canonical.sqlite3"
    summary = loader.load_and_run_p2p(export_dir, db_path=db_path)
    assert summary["P2P_4_SPLIT_ORDERS"]["status"] == "CLEAN"

    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT qty_e4, unit_price_e6, amount_minor FROM l0_po_lines WHERE po_key = 'PO-1'"
        ).fetchone()
    assert row == (200000, 46000000, 92000)


def test_parity_comparator_requires_tier1_and_tier2_equality(tmp_path: Path) -> None:
    orchestrator = _load_module("verificar_erp_chaos", ORCHESTRATOR_PATH)
    tier1 = {
        "mode": "fake",
        "seed": 42,
        "provenance_tag": "SYNTHETIC",
        "passed": True,
        "s1": {
            "subject_returncode": 0,
            "verdict": {
                "passed": True,
                "checks": {"a": True},
                "gemba": {"T": 7, "e_r": 3, "e_g": 4},
                "summary": {"timeout_faults_seen": 1},
            },
            "divergences": [{"sku": "SKU-004", "classification": "HIDDEN_STOCK"}],
            "p2p": {"P2P_4_SPLIT_ORDERS": {"status": "CLEAN", "violation_count": 0, "reason": None}},
            "envelope_count": 5,
            "envelope_verify_returncode": 0,
            "reset_metrics": None,
        },
        "s2_compliant": {
            "p2p": {"P2P_4_SPLIT_ORDERS": {"status": "CLEAN", "violation_count": 0, "reason": None}},
            "violation_count": 0,
        },
        "s2_naive": {"p2p": {}, "violation_count": 1},
        "bpi2019_smoke": {
            "passed": True,
            "returncode": 0,
            "envelope_verify_returncode": 0,
            "envelope_count": 2,
        },
    }
    tier2_ok = json.loads(json.dumps(tier1))
    tier2_ok["mode"] = "live"
    tier2_ok["s1"]["reset_metrics"] = {"sha256_match": True}
    checks_ok = orchestrator.compare_tier_parity(tier1, tier2_ok)
    assert all(checks_ok.values())

    tier2_bad = json.loads(json.dumps(tier2_ok))
    tier2_bad["s1"]["reset_metrics"] = {"sha256_match": False}
    checks_bad = orchestrator.compare_tier_parity(tier1, tier2_bad)
    assert checks_bad["tier2_reset_sha256_match"] is False

    tier2_zero_env = json.loads(json.dumps(tier2_ok))
    tier2_zero_env["s1"]["envelope_count"] = 0
    assert orchestrator.compare_tier_parity(tier1, tier2_zero_env)["s1_envelopes_non_empty_and_equal"] is False


def test_evaluate_single_passed_fails_closed_on_zero_envelopes_or_faults() -> None:
    orchestrator = _load_module("verificar_erp_chaos", ORCHESTRATOR_PATH)
    s1_p2p = {
        code: {"status": "CLEAN", "violation_count": 0, "reason": None}
        for code in orchestrator.EVALUABLE_P2P_CODES
    }
    for code in orchestrator.NON_EVALUABLE_P2P_CODES:
        s1_p2p[code] = {"status": "NOT_EVALUABLE", "violation_count": 0, "reason": "missing"}

    base_summary = {
        "mode": "fake",
        "seed": 42,
        "provenance_tag": "SYNTHETIC",
        "s1": {
            "subject_returncode": 0,
            "verdict": {
                "passed": True,
                "summary": {"timeout_faults_seen": 1},
            },
            "p2p": s1_p2p,
            "envelope_count": 5,
            "envelope_verify_returncode": 0,
        },
        "s2_compliant": {
            "violation_count": 0,
            "p2p": {"P2P_4_SPLIT_ORDERS": {"status": "CLEAN", "violation_count": 0, "reason": None}},
        },
        "s2_naive": {
            "violation_count": 1,
            "p2p": {"P2P_4_SPLIT_ORDERS": {"status": "VIOLATIONS", "violation_count": 1, "reason": None}},
        },
        "bpi2019_smoke": {
            "passed": True,
            "returncode": 0,
            "envelope_verify_returncode": 0,
            "envelope_count": 2,
        },
    }
    assert orchestrator._evaluate_single_passed(base_summary) is True

    zero_env = json.loads(json.dumps(base_summary))
    zero_env["s1"]["envelope_count"] = 0
    assert orchestrator._evaluate_single_passed(zero_env) is False

    zero_faults = json.loads(json.dumps(base_summary))
    zero_faults["s1"]["verdict"]["summary"]["timeout_faults_seen"] = 0
    assert orchestrator._evaluate_single_passed(zero_faults) is False

    empty_bpi = json.loads(json.dumps(base_summary))
    empty_bpi["bpi2019_smoke"]["envelope_count"] = 0
    assert orchestrator._evaluate_single_passed(empty_bpi) is False


def test_costura_p2p_loader_handles_string_db_path_reuse_and_short_csv_rows(tmp_path: Path) -> None:
    loader = _load_module("costura_p2p_loader", LOADER_PATH)
    export_dir = tmp_path / "erp_export"
    export_dir.mkdir(parents=True, exist_ok=True)
    # Short CSV rows omit trailing columns (e.g., status on po_lines, site_id on receipt_lines,
    # unit_price_e6 on bill_lines) -> DictReader sets missing keys to None.
    (export_dir / "po_lines.csv").write_text(
        "po_key,line_no,document_number,vendor_key,sku,qty_e4,unit_price_e6,amount_minor,currency,created_date,site_id,status\n"
        "PO-1,1,PO/1,Vendor-Beta,SKU-010,200000,46000000,92000,USD,2026-09-19,WH-01\n",
        encoding="utf-8",
    )
    (export_dir / "receipt_lines.csv").write_text(
        "receipt_key,line_no,po_key,vendor_key,sku,qty_e4,received_date,site_id\n"
        "REC-1,1,PO-1,Vendor-Beta,SKU-010,200000,2026-09-20\n",
        encoding="utf-8",
    )
    (export_dir / "bill_lines.csv").write_text(
        "bill_key,line_no,vendor_key,bill_number,po_key,sku,qty_e4,unit_price_e6,amount_minor,currency,bill_date,status\n",
        encoding="utf-8",
    )
    (export_dir / "adjustment_lines.csv").write_text(
        "adjustment_key,line_no,sku,qty_e4,adjusted_date,reason,posted_by,site_id\n",
        encoding="utf-8",
    )
    (export_dir / "l0_meta.json").write_text(
        json.dumps(
            {
                "provided": ["po_lines", "receipt_lines", "bill_lines", "adjustment_lines"],
                "columns": {
                    "po_lines": [
                        "po_key",
                        "line_no",
                        "document_number",
                        "vendor_key",
                        "sku",
                        "qty_e4",
                        "unit_price_e6",
                        "amount_minor",
                        "currency",
                        "created_date",
                        "site_id",
                        "status",
                    ],
                    "receipt_lines": [
                        "receipt_key",
                        "line_no",
                        "po_key",
                        "vendor_key",
                        "sku",
                        "qty_e4",
                        "received_date",
                        "site_id",
                    ],
                    "bill_lines": [
                        "bill_key",
                        "line_no",
                        "vendor_key",
                        "bill_number",
                        "po_key",
                        "sku",
                        "qty_e4",
                        "unit_price_e6",
                        "amount_minor",
                        "currency",
                        "bill_date",
                        "status",
                    ],
                    "adjustment_lines": [
                        "adjustment_key",
                        "line_no",
                        "sku",
                        "qty_e4",
                        "adjusted_date",
                        "reason",
                        "posted_by",
                        "site_id",
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    # Short CSV row omitting an _INT_COLUMNS cell (elapsed_seconds) must return None, not raise TypeError
    short_steps = tmp_path / "short_steps.csv"
    short_steps.write_text(
        "step_key,po_key,sku,step_class,started_at_utc,ended_at_utc,elapsed_seconds,actor_key,calendar\n"
        "STEP-1,PO-1,SKU-010,APPROVAL_QUEUE,2026-09-19T00:00:00Z,2026-09-19T00:01:00Z\n",
        encoding="utf-8",
    )
    parsed_steps = loader._parse_csv_rows(short_steps, "approval_steps")
    assert parsed_steps[0]["elapsed_seconds"] is None
    assert parsed_steps[0]["actor_key"] is None

    db_str = str(tmp_path / "reused_str.sqlite3")
    res1 = loader.load_and_run_p2p(export_dir, db_path=db_str)
    res2 = loader.load_and_run_p2p(export_dir, db_path=db_str)
    assert res1["P2P_5_RECEIPT_WITHOUT_BACKING"]["status"] == "CLEAN"
    assert res2 == res1


def test_src_has_zero_cross_repo_imports() -> None:
    src_root = RAIZ / "src"
    for py_file in src_root.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root_mod = alias.name.split(".", 1)[0]
                    assert root_mod not in FORBIDDEN_CROSS_REPO_ROOTS, (
                        f"Cross-repo import {alias.name!r} forbidden in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                root_mod = node.module.split(".", 1)[0]
                assert root_mod not in FORBIDDEN_CROSS_REPO_ROOTS, (
                    f"Cross-repo import {node.module!r} forbidden in {py_file}"
                )
