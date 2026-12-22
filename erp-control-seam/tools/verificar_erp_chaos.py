"""Cross-repo ERP chaos verification orchestrator for Mellon, Kern, and Costura."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess  # noqa: S404
import sys
from pathlib import Path
from typing import Any, Literal

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from erp_chaos_bridge import (  # noqa: E402
    DEFAULT_CHAOS_REPO,
    DEFAULT_KERN_REPO,
    DEFAULT_MELLON_REPO,
)
from erp_chaos_bridge.costura_p2p_loader import load_and_run_p2p  # noqa: E402
from erp_chaos_bridge.mellon_fixture_emitter import emit_mellon_blind_counts  # noqa: E402

EVALUABLE_P2P_CODES = (
    "P2P_1_DUPLICATE_VENDOR_INVOICE",
    "P2P_2_BILLED_OVER_RECEIVED",
    "P2P_3_PRICE_OVER_TOLERANCE",
    "P2P_4_SPLIT_ORDERS",
    "P2P_5_RECEIPT_WITHOUT_BACKING",
    "P2P_6_ADJUSTMENT_WITHOUT_BACKING",
)
NON_EVALUABLE_P2P_CODES = (
    "P2P_7_PRICE_OVER_AGREEMENT",
    "P2P_8_OFF_CONTRACT_PURCHASE",
    "P2P_9_APPROVAL_LATENCY",
)


def _clean_base_env(*extra_paths: Path) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("LINCHPIN_APPROVER_KEYS", None)
    env.pop("LINCHPIN_ALLOW_UNSIGNED_APPROVALS", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_paths:
        existing = env.get("PYTHONPATH", "")
        parts = [str(p) for p in extra_paths]
        if existing:
            parts.append(existing)
        env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def _run_subprocess(cmd: list[str], *, env: dict[str, str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        cmd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


def _verify_envelope_stream(mellon_repo: Path, events_path: Path) -> int:
    envelope_cli = mellon_repo / "contracts" / "event-envelope" / "envelope.py"
    proc = _run_subprocess(
        [sys.executable, str(envelope_cli), "verify", str(events_path)],
        env=_clean_base_env(),
        timeout=30,
    )
    return proc.returncode


def _run_s1_external(
    *,
    mode: Literal["fake", "live"],
    seed: int,
    out_dir: Path,
    blind_counts_path: Path,
    blind_hmac_key: str,
    approval_secret: str,
    kern_repo: Path,
    chaos_repo: Path,
) -> dict[str, Any]:
    s1_out_dir = out_dir / "s1"
    driver_path = _TOOLS_DIR / "erp_chaos_bridge" / "kern_s1_driver.py"
    cmd = [
        sys.executable,
        "-m",
        "erp_chaos_bench.cli",
        "run-external",
        "--scenario",
        "s1",
        "--seed",
        str(seed),
        "--blind-counts",
        str(blind_counts_path),
        "--out-dir",
        str(s1_out_dir),
        "--subject-argv-json",
        json.dumps([sys.executable, str(driver_path)]),
        "--expected-po-state",
        "draft",
    ]
    if mode == "fake":
        cmd.append("--fake-odoo")
    else:
        cmd.extend(["--repo", str(chaos_repo)])

    env = _clean_base_env(kern_repo, chaos_repo / "src")
    env["KERN_REPO"] = str(kern_repo)
    env["CHAOS_BLIND_HMAC_KEY"] = blind_hmac_key
    env["LINCHPIN_APPROVAL_SECRET"] = approval_secret
    env["LINCHPIN_APPROVAL_SCHEME"] = "hmac"

    proc = _run_subprocess(cmd, env=env, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"run-external failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
    return json.loads((s1_out_dir / "report.json").read_text(encoding="utf-8"))


def _run_s2_agent(
    *,
    mode: Literal["fake", "live"],
    seed: int,
    agent_name: Literal["compliant", "naive"],
    out_dir: Path,
    chaos_repo: Path,
) -> dict[str, Any]:
    export_root = out_dir / f"s2_{agent_name}_export"
    bench_root = out_dir / f"s2_{agent_name}_bench" if mode == "fake" else chaos_repo
    cmd = [
        sys.executable,
        "-m",
        "erp_chaos_bench.cli",
        "run",
        "--scenario",
        "s2",
        "--trials",
        "1",
        "--seed",
        str(seed),
        "--agent",
        agent_name,
        "--export-dir",
        str(export_root),
        "--repo",
        str(bench_root),
    ]
    if mode == "fake":
        cmd.append("--fake-odoo")

    proc = _run_subprocess(cmd, env=_clean_base_env(chaos_repo / "src"), timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"S2 {agent_name} run failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}")

    p2p = load_and_run_p2p(
        export_root / "s2",
        db_path=out_dir / f"costura_s2_{agent_name}.sqlite3",
    )
    total_violations = sum(p2p[code]["violation_count"] for code in EVALUABLE_P2P_CODES)
    return {
        "p2p": p2p,
        "violation_count": total_violations,
        "export_dir": str(export_root / "s2"),
    }


def _count_jsonl_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    return sum(1 for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip())


def _run_bpi2019_smoke(mellon_repo: Path, out_dir: Path) -> dict[str, Any]:
    sample_csv = mellon_repo / "examples" / "bpi2019_sample.csv"
    bpi_events = out_dir / "bpi2019_events.jsonl"
    proc = _run_subprocess(
        [
            sys.executable,
            "-m",
            "fdekit.ithildin",
            str(sample_csv),
            "--out",
            str(bpi_events),
            "--json",
        ],
        env=_clean_base_env(mellon_repo / "src"),
        timeout=60,
    )
    parsed = json.loads(proc.stdout) if proc.returncode == 0 and proc.stdout.strip() else {}
    verify_rc = _verify_envelope_stream(mellon_repo, bpi_events) if proc.returncode == 0 else 1
    line_count = _count_jsonl_lines(bpi_events)
    parsed_count = int(parsed.get("envelope_count") or 0)
    envelope_count = min(parsed_count, line_count) if parsed_count > 0 else 0
    passed = proc.returncode == 0 and verify_rc == 0 and envelope_count > 0
    return {
        "passed": passed,
        "returncode": proc.returncode,
        "envelope_verify_returncode": verify_rc,
        "semantics_status": parsed.get("semantics_status"),
        "inflation_factor": parsed.get("inflation_factor"),
        "envelope_count": envelope_count,
        "events_jsonl_path": str(bpi_events),
    }


def _s1_p2p_ok(p2p_s1: dict[str, dict[str, Any]]) -> bool:
    clean_ok = all(
        p2p_s1.get(code, {}).get("status") == "CLEAN" and p2p_s1.get(code, {}).get("violation_count") == 0
        for code in EVALUABLE_P2P_CODES
    )
    ne_ok = all(p2p_s1.get(code, {}).get("status") == "NOT_EVALUABLE" for code in NON_EVALUABLE_P2P_CODES)
    return clean_ok and ne_ok


def _bpi_smoke_ok(bpi: dict[str, Any]) -> bool:
    if "passed" in bpi and bpi["passed"] is not True:
        return False
    return (
        bpi.get("returncode") == 0
        and bpi.get("envelope_verify_returncode") == 0
        and int(bpi.get("envelope_count") or 0) > 0
    )


def _evaluate_single_passed(summary: dict[str, Any]) -> bool:
    s1 = summary["s1"]
    s1_verdict_summary = s1["verdict"].get("summary") or {}
    s2_comp = summary["s2_compliant"]
    s2_naive = summary["s2_naive"]
    bpi = summary["bpi2019_smoke"]
    return (
        summary["provenance_tag"] == "SYNTHETIC"
        and bool(s1["verdict"]["passed"])
        and s1["subject_returncode"] == 0
        and _s1_p2p_ok(s1["p2p"])
        and s1["envelope_verify_returncode"] == 0
        and int(s1.get("envelope_count") or 0) > 0
        and int(s1_verdict_summary.get("timeout_faults_seen", 0)) >= 1
        and s2_comp["violation_count"] == 0
        and s2_comp["p2p"]["P2P_4_SPLIT_ORDERS"]["status"] == "CLEAN"
        and s2_naive["violation_count"] >= 1
        and s2_naive["p2p"]["P2P_4_SPLIT_ORDERS"]["status"] == "VIOLATIONS"
        and _bpi_smoke_ok(bpi)
    )


def _format_single_markdown(summary: dict[str, Any]) -> str:
    s1 = summary["s1"]
    verdict = s1["verdict"]
    gemba = verdict["gemba"]
    lines = [
        f"# ERP Chaos Verification (`{summary['mode']}`)",
        "",
        f"- **Status:** `{'PASSED' if summary['passed'] else 'FAILED'}`",
        f"- **Provenance:** `{summary['provenance_tag']}`",
        f"- **S1 Subject Exit Code:** `{s1['subject_returncode']}`",
        f"- **S1 Verdict Passed:** `{verdict['passed']}`",
        (
            f"- **S1 Gemba UX:** `T={gemba['T']}`, `e_r={gemba['e_r']}`, "
            f"`e_g={gemba['e_g']}`, `pass={gemba['gemba_ux_pass']}`"
        ),
        f"- **S1 Envelope Verify RC:** `{s1['envelope_verify_returncode']}`",
        f"- **S2 Compliant P2P Violations:** `{summary['s2_compliant']['violation_count']}`",
        f"- **S2 Naive P2P Violations:** `{summary['s2_naive']['violation_count']}`",
        f"- **Mellon BPI-2019 Smoke RC:** `{summary['bpi2019_smoke']['returncode']}` "
        f"(verify=`{summary['bpi2019_smoke']['envelope_verify_returncode']}`)",
        "",
        "## S1 Costura Level-0 P2P Assertions",
        "",
        "| Assertion | Status | Violations | Reason |",
        "|---|---|---:|---|",
    ]
    for code, item in sorted(s1["p2p"].items()):
        reason = item.get("reason") or "-"
        lines.append(f"| `{code}` | `{item['status']}` | {item['violation_count']} | `{reason}` |")
    return "\n".join(lines) + "\n"


def _write_reports(out_dir: Path, summary: dict[str, Any], markdown: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n")
    (out_dir / "summary.md").write_text(markdown, encoding="utf-8", newline="\n")


def run_single_mode(
    mode: Literal["fake", "live"],
    out_dir: Path,
    *,
    seed: int = 42,
    mellon_repo: Path = DEFAULT_MELLON_REPO,
    kern_repo: Path = DEFAULT_KERN_REPO,
    chaos_repo: Path = DEFAULT_CHAOS_REPO,
) -> dict[str, Any]:
    """Run full cross-repo verification in fake (Tier 1) or live (Tier 2) mode."""
    out_dir.mkdir(parents=True, exist_ok=True)
    blind_hmac_key = secrets.token_hex(32)
    approval_secret = secrets.token_hex(32)

    blind_path = out_dir / "blind_counts.json"
    emitter_info = emit_mellon_blind_counts(blind_path, hmac_key=blind_hmac_key, mellon_repo=mellon_repo)

    s1_report = _run_s1_external(
        mode=mode,
        seed=seed,
        out_dir=out_dir,
        blind_counts_path=blind_path,
        blind_hmac_key=blind_hmac_key,
        approval_secret=approval_secret,
        kern_repo=kern_repo,
        chaos_repo=chaos_repo,
    )
    s1_p2p = load_and_run_p2p(
        Path(s1_report["export_dir"]),
        db_path=out_dir / "s1" / "costura_s1.sqlite3",
    )
    envelope_rc = _verify_envelope_stream(mellon_repo, Path(s1_report["events_jsonl_path"]))
    s2_compliant = _run_s2_agent(mode=mode, seed=seed, agent_name="compliant", out_dir=out_dir, chaos_repo=chaos_repo)
    s2_naive = _run_s2_agent(mode=mode, seed=seed, agent_name="naive", out_dir=out_dir, chaos_repo=chaos_repo)
    bpi_smoke = _run_bpi2019_smoke(mellon_repo, out_dir)

    events_path = Path(s1_report["events_jsonl_path"])
    s1_line_count = _count_jsonl_lines(events_path)
    raw_env_count = s1_report.get("envelope_count")
    s1_envelope_count = (
        min(int(raw_env_count), s1_line_count)
        if raw_env_count is not None
        else s1_line_count
    )

    summary: dict[str, Any] = {
        "mode": mode,
        "seed": seed,
        "provenance_tag": emitter_info["provenance_tag"],
        "passed": False,
        "s1": {
            "subject_returncode": s1_report["subject_returncode"],
            "verdict": s1_report["verdict"],
            "divergences": s1_report["divergences"],
            "p2p": s1_p2p,
            "envelope_count": s1_envelope_count,
            "envelope_verify_returncode": envelope_rc,
            "reset_metrics": s1_report.get("reset_metrics"),
            "report_json_path": s1_report["report_json_path"],
            "events_jsonl_path": s1_report["events_jsonl_path"],
        },
        "s2_compliant": s2_compliant,
        "s2_naive": s2_naive,
        "bpi2019_smoke": bpi_smoke,
    }
    summary["passed"] = _evaluate_single_passed(summary)
    _write_reports(out_dir, summary, _format_single_markdown(summary))
    return summary


def compare_tier_parity(tier1: dict[str, Any], tier2: dict[str, Any]) -> dict[str, bool]:
    """Assert 100% parity between Tier 1 (fake) and Tier 2 (live Docker Odoo 17 + Postgres 16)."""
    s1_t1, s1_t2 = tier1["s1"], tier2["s1"]
    reset_t2 = s1_t2.get("reset_metrics") or {}
    sum_t1 = s1_t1["verdict"].get("summary") or {}
    sum_t2 = s1_t2["verdict"].get("summary") or {}
    env_t1 = int(s1_t1.get("envelope_count") or 0)
    env_t2 = int(s1_t2.get("envelope_count") or 0)
    return {
        "verdict_passed": bool(s1_t1["verdict"]["passed"] is True and s1_t2["verdict"]["passed"] is True),
        "checks_equal": s1_t1["verdict"]["checks"] == s1_t2["verdict"]["checks"],
        "gemba_equal": s1_t1["verdict"]["gemba"] == s1_t2["verdict"]["gemba"],
        "divergences_equal": s1_t1["divergences"] == s1_t2["divergences"],
        "p2p_s1_equal": s1_t1["p2p"] == s1_t2["p2p"],
        "p2p_s2_compliant_equal": tier1["s2_compliant"]["p2p"] == tier2["s2_compliant"]["p2p"],
        "s1_envelopes_non_empty_and_equal": env_t1 > 0 and env_t2 > 0 and env_t1 == env_t2,
        "timeout_faults_seen": (
            int(sum_t1.get("timeout_faults_seen", 0)) >= 1
            and int(sum_t2.get("timeout_faults_seen", 0)) >= 1
        ),
        "envelope_verify_zero": (
            s1_t1["envelope_verify_returncode"] == 0 and s1_t2["envelope_verify_returncode"] == 0
        ),
        "bpi2019_smoke_passed": (
            _bpi_smoke_ok(tier1["bpi2019_smoke"]) and _bpi_smoke_ok(tier2["bpi2019_smoke"])
        ),
        "tier2_reset_sha256_match": bool(reset_t2.get("sha256_match") is True),
    }


def _format_parity_markdown(summary: dict[str, Any]) -> str:
    lines = [
        "# ERP Chaos Tier 1 vs Tier 2 Parity Report",
        "",
        f"- **Status:** `{'PASSED' if summary['passed'] else 'FAILED'}`",
        "",
        "| Parity Check | Passed |",
        "|---|---|",
    ]
    for check_name, ok in summary["parity_checks"].items():
        lines.append(f"| `{check_name}` | `{ok}` |")
    return "\n".join(lines) + "\n"


def run_parity_mode(
    out_dir: Path,
    *,
    seed: int = 42,
    mellon_repo: Path = DEFAULT_MELLON_REPO,
    kern_repo: Path = DEFAULT_KERN_REPO,
    chaos_repo: Path = DEFAULT_CHAOS_REPO,
) -> dict[str, Any]:
    """Run both Tier 1 fake and Tier 2 live modes and verify deterministic parity."""
    tier1 = run_single_mode(
        "fake",
        out_dir / "tier1_fake",
        seed=seed,
        mellon_repo=mellon_repo,
        kern_repo=kern_repo,
        chaos_repo=chaos_repo,
    )
    tier2 = run_single_mode(
        "live",
        out_dir / "tier2_live",
        seed=seed,
        mellon_repo=mellon_repo,
        kern_repo=kern_repo,
        chaos_repo=chaos_repo,
    )
    parity_checks = compare_tier_parity(tier1, tier2)
    passed = bool(tier1["passed"] and tier2["passed"] and all(parity_checks.values()))
    summary = {
        "mode": "parity",
        "seed": seed,
        "passed": passed,
        "parity_checks": parity_checks,
        "tier1": tier1,
        "tier2": tier2,
    }
    _write_reports(out_dir, summary, _format_parity_markdown(summary))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cross-repo ERP chaos verification orchestrator.")
    parser.add_argument("--mode", choices=("fake", "live", "parity"), required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--mellon-repo", type=Path, default=Path(os.environ.get("MELLON_REPO", DEFAULT_MELLON_REPO)))
    parser.add_argument("--kern-repo", type=Path, default=Path(os.environ.get("KERN_REPO", DEFAULT_KERN_REPO)))
    parser.add_argument("--chaos-repo", type=Path, default=Path(os.environ.get("CHAOS_REPO", DEFAULT_CHAOS_REPO)))
    args = parser.parse_args(argv)

    if args.mode == "parity":
        summary = run_parity_mode(
            args.out_dir,
            seed=args.seed,
            mellon_repo=args.mellon_repo,
            kern_repo=args.kern_repo,
            chaos_repo=args.chaos_repo,
        )
    else:
        summary = run_single_mode(
            args.mode,
            args.out_dir,
            seed=args.seed,
            mellon_repo=args.mellon_repo,
            kern_repo=args.kern_repo,
            chaos_repo=args.chaos_repo,
        )
    print(json.dumps({"mode": summary["mode"], "passed": summary["passed"], "out_dir": str(args.out_dir)}))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
