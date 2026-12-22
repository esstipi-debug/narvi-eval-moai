"""Isolated multi-component test runner for the Narvi technical evaluation repo.

Runs each subproject in isolated subprocesses (avoiding top-level `src/`
collisions between `kern/` and `erp-control-seam/`). Uses uncontended Phase 0
checks followed by a unified Longest-Processing-Time (LPT) work-stealing pool
with single-threaded BLAS/Numba settings.
"""

from __future__ import annotations

import ast
import concurrent.futures
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent

_SHARDED_KERN_FILES: tuple[tuple[str, int], ...] = (
    ("tests/test_packages.py", 6),
)

_HEAVY_KERN_FILES = (
    "tests/test_coupled_state_space_verification.py",
    "tests/test_packages_fanout.py",
    "tests/test_simworld_shocks.py",
)

_KERN_WEIGHT_BOOST: dict[str, int] = {
    "tests/test_bateria_comprobaciones.py": 420_000,
    "tests/test_simworld_phantom.py": 420_000,
    "tests/test_estado_del_operador_sin_clave.py": 410_000,
    "tests/test_simworld_runners.py": 410_000,
    "tests/test_capability_smoke.py": 330_000,
    "tests/test_pre_commercial_opt_in.py": 310_000,
    "tests/test_aprobacion_de_sitios_sin_clave.py": 300_000,
    "tests/test_scm_agent.py": 290_000,
    "tests/test_physical_metamorphic_and_perf.py": 270_000,
    "tests/test_trunk_core.py": 260_000,
    "tests/test_simworld_scorer.py": 240_000,
    "tests/test_claves_de_idempotencia.py": 240_000,
    "tests/test_simworld_e2e.py": 220_000,
    "tests/test_negativa_no_es_cero.py": 210_000,
    "tests/test_autonomy.py": 210_000,
    "tests/test_demo_workbook_stock_gap.py": 190_000,
    "tests/test_intake_reading.py": 180_000,
    "tests/test_negotiation_engine.py": 180_000,
}
_UNCONTENDED_KERN_FILE = "tests/test_canonical_sku_phase1.py"
_PASSED_RE = re.compile(r"(\d+)\s+passed\b")
_SKIPPED_RE = re.compile(r"(\d+)\s+skipped\b")
_SUMMARY_RE = re.compile(r"\b\d+\s+(?:passed|skipped|failed|error)\b.*\bin\s+[\d.]+s\b")


@dataclass(frozen=True)
class _WorkUnit:
    label: str
    cwd: Path
    pythonpath: Path
    args: tuple[str, ...]
    weight: int


def _clean_env(pythonpath: Path | None) -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if key == "ANTHROPIC_API_KEY" or key.startswith(("NARVI_", "KERN_", "LINCHPIN_", "INTAKE_RS_")):
            env.pop(key, None)
    env["NARVI_KERN_PATH"] = str(ROOT / "kern")
    env["NARVI_SEAM_PATH"] = str(ROOT / "erp-control-seam")
    env["NARVI_MELLON_CONTRACT_PATH"] = str(ROOT / "contracts" / "event-envelope" / "envelope.py")
    env["NARVI_PYTHON_KERN"] = sys.executable
    env["KERN_DISABLE_FASTEMBED"] = "1"
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env["PYTHONPYCACHEPREFIX"] = str(Path(tempfile.gettempdir()) / "narvi_eval_pycache")
    env["PYTHONUTF8"] = "1"
    env["OMP_NUM_THREADS"] = "1"
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    env["NUMBA_NUM_THREADS"] = "1"
    env["VECLIB_MAXIMUM_THREADS"] = "1"
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    else:
        env.pop("PYTHONPATH", None)
    return env


def _run_step(name: str, cmd: list[str], *, cwd: Path, pythonpath: Path | None) -> tuple[float, str]:
    print(f"\n=== [{name}] ===", flush=True)
    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=_clean_env(pythonpath),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    elapsed = time.perf_counter() - t0
    if proc.stdout:
        print(proc.stdout.rstrip(), flush=True)
    if proc.returncode != 0:
        if proc.stderr:
            print(proc.stderr.rstrip(), file=sys.stderr, flush=True)
        raise SystemExit(f"[FAIL] {name} exited with code {proc.returncode} after {elapsed:.1f}s")
    print(f"[PASS] {name} in {elapsed:.1f}s", flush=True)
    return elapsed, proc.stdout


def _shard_paths(
    paths: list[Path],
    project_dir: Path,
    n_batches: int,
    weight_boost: dict[str, int] | None = None,
) -> list[tuple[tuple[str, ...], int]]:
    boost = weight_boost or {}

    def _cost(path: Path) -> int:
        rel = path.relative_to(project_dir).as_posix()
        return path.stat().st_size + boost.get(rel, 0)

    ordered = sorted(paths, key=_cost, reverse=True)
    if not ordered:
        return []
    count = max(1, min(n_batches, len(ordered)))
    buckets: list[list[str]] = [[] for _ in range(count)]
    loads = [0 for _ in range(count)]
    for path in ordered:
        idx = min(range(count), key=loads.__getitem__)
        buckets[idx].append(path.relative_to(project_dir).as_posix())
        loads[idx] += _cost(path)
    return sorted(
        [(tuple(b), loads[i]) for i, b in enumerate(buckets) if b],
        key=lambda item: item[1],
        reverse=True,
    )


def _parse_counts(text: str) -> tuple[int, int]:
    passed = sum(int(m) for m in _PASSED_RE.findall(text))
    skipped = sum(int(m) for m in _SKIPPED_RE.findall(text))
    return passed, skipped


def _ast_weighted_targets(file_path: Path, rel: str) -> list[tuple[str, int]]:
    """Extract top-level and Test* class test targets with LPT cost heuristics via AST."""
    src = file_path.read_text(encoding="utf-8")
    lines = src.splitlines()
    tree = ast.parse(src, filename=rel)

    def _weight(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
        end = node.end_lineno or node.lineno
        body = "\n".join(lines[node.lineno - 1 : end])
        if "_run(" in body and "SCALE" in body and "GROWTH" in body:
            return 30
        if "_run(" in body and ("SCALE" in body or "RETAINER_EJECUTIVO" in body):
            return 20
        if "_run(" in body and "GROWTH" in body:
            return 10
        if "_run(" in body:
            return 4
        return 1

    targets: list[tuple[str, int]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_"):
            targets.append((f"{rel}::{node.name}", _weight(node)))
        elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name.startswith("test_"):
                    targets.append((f"{rel}::{node.name}::{sub.name}", _weight(sub)))
    return targets


def _build_phase1_units() -> list[_WorkUnit]:
    units: list[_WorkUnit] = []

    # 1. Slow single-file Kern tests sharded by weighted AST targets + heavy Kern files scheduled first (LPT)
    kern_dir = ROOT / "kern"
    all_kern = sorted((kern_dir / "tests").rglob("test_*.py"))
    kern_by_rel = {p.relative_to(kern_dir).as_posix(): p for p in all_kern}

    scheduled_kern: set[str] = {_UNCONTENDED_KERN_FILE} if _UNCONTENDED_KERN_FILE in kern_by_rel else set()
    for rel, n_shards in _SHARDED_KERN_FILES:
        if rel in kern_by_rel and rel not in scheduled_kern:
            weighted_items = _ast_weighted_targets(kern_by_rel[rel], rel)
            if len(weighted_items) >= n_shards:
                buckets: list[list[str]] = [[] for _ in range(n_shards)]
                loads = [0 for _ in range(n_shards)]
                for target, wt in sorted(weighted_items, key=lambda x: x[1], reverse=True):
                    idx = min(range(n_shards), key=loads.__getitem__)
                    buckets[idx].append(target)
                    loads[idx] += wt
                non_empty = [(tuple(b), loads[i]) for i, b in enumerate(buckets) if b]
                for idx, (bucket, bucket_load) in enumerate(non_empty, 1):
                    units.append(
                        _WorkUnit(
                            f"kern:{rel}[{idx}/{len(non_empty)}]",
                            kern_dir,
                            kern_dir,
                            bucket,
                            20_000_000 + bucket_load,
                        )
                    )
            else:
                units.append(_WorkUnit(f"kern:{rel}", kern_dir, kern_dir, (rel,), 20_000_000))
            scheduled_kern.add(rel)

    for rel in _HEAVY_KERN_FILES:
        if rel in kern_by_rel and rel not in scheduled_kern:
            p = kern_by_rel[rel]
            units.append(_WorkUnit(f"kern:{rel}", kern_dir, kern_dir, (rel,), 10_000_000 + p.stat().st_size))
            scheduled_kern.add(rel)

    # 2. narvi-plataforma unit
    plat_dir = ROOT / "narvi-plataforma"
    plat_tests = sorted(plat_dir.glob("test_*.py"))
    units.append(
        _WorkUnit(
            "narvi-plataforma",
            plat_dir,
            plat_dir,
            tuple(p.name for p in plat_tests),
            3_000_000,
        )
    )

    # 3. erp-control-seam (2 size-balanced shards)
    seam_dir = ROOT / "erp-control-seam"
    seam_src = seam_dir / "src"
    all_seam = sorted((seam_dir / "tests").rglob("test_*.py"))
    seam_shards = _shard_paths(all_seam, seam_dir, 2)
    scheduled_seam: set[str] = set()
    for i, (rel_tuple, load) in enumerate(seam_shards, 1):
        units.append(_WorkUnit(f"seam:{i}/{len(seam_shards)}", seam_dir, seam_src, rel_tuple, 4_000_000 + load))
        scheduled_seam.update(rel_tuple)
    assert scheduled_seam == {p.relative_to(seam_dir).as_posix() for p in all_seam}

    # 4. Remaining Kern tests packed into 26 balanced batches (scheduled ahead of seam/plataforma)
    rem_kern = [p for rel, p in sorted(kern_by_rel.items()) if rel not in scheduled_kern]
    for i, (rel_tuple, load) in enumerate(
        _shard_paths(rem_kern, kern_dir, 26, weight_boost=_KERN_WEIGHT_BOOST),
        1,
    ):
        units.append(_WorkUnit(f"kern:b{i:02d}", kern_dir, kern_dir, rel_tuple, 8_000_000 + load))
        scheduled_kern.update(rel_tuple)
    assert scheduled_kern == set(kern_by_rel)

    units.sort(key=lambda u: u.weight, reverse=True)
    return units


def main() -> int:
    serial = "--serial" in sys.argv[1:]
    cpus = os.cpu_count() or 4
    t_start = time.perf_counter()

    stream_files = sorted(str(p) for p in (ROOT / "narvi-plataforma" / "eventos").glob("*.jsonl"))
    _run_step(
        "contracts/event-envelope verify",
        [sys.executable, str(ROOT / "contracts" / "event-envelope" / "envelope.py"), "verify", *stream_files],
        cwd=ROOT,
        pythonpath=None,
    )
    _run_step(
        "narvi-plataforma HTML parity",
        [sys.executable, "armar.py", "--verificar"],
        cwd=ROOT / "narvi-plataforma",
        pythonpath=ROOT / "narvi-plataforma",
    )

    kern_dir = ROOT / "kern"
    total_passed = 0
    total_skipped = 0
    if (kern_dir / _UNCONTENDED_KERN_FILE).is_file():
        _, p0_out = _run_step(
            f"kern uncontended:{_UNCONTENDED_KERN_FILE}",
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", _UNCONTENDED_KERN_FILE],
            cwd=kern_dir,
            pythonpath=kern_dir,
        )
        p, s = _parse_counts(p0_out)
        total_passed += p
        total_skipped += s

    units = _build_phase1_units()
    max_workers = 1 if serial else min(16, cpus)
    print(f"\n=== [Phase 1: {len(units)} units across {max_workers} workers (LPT)] ===", flush=True)

    lock = threading.Lock()
    active_procs: set[subprocess.Popen[str]] = set()
    failures: list[tuple[_WorkUnit, int, str, str]] = []

    def _run_unit(unit: _WorkUnit) -> tuple[_WorkUnit, int, float, str, str]:
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "--tb=short", *unit.args],
            cwd=str(unit.cwd),
            env=_clean_env(unit.pythonpath),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        with lock:
            active_procs.add(proc)
        try:
            out, err = proc.communicate()
        finally:
            with lock:
                active_procs.discard(proc)
        return unit, proc.returncode, time.perf_counter() - t0, out, err

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
            futs = [ex.submit(_run_unit, u) for u in units]
            for fut in concurrent.futures.as_completed(futs):
                unit, rc, dt, out, err = fut.result()
                summary_line = next(
                    (ln.strip() for ln in reversed(out.splitlines()) if _SUMMARY_RE.search(ln)),
                    next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip()), f"rc={rc}"),
                )
                p, s = _parse_counts(summary_line)
                total_passed += p
                total_skipped += s
                tag = "PASS" if rc == 0 else "FAIL"
                print(f"  [{tag}] {unit.label:<46s} {dt:5.1f}s | {summary_line[:80]}", flush=True)
                if rc != 0:
                    failures.append((unit, rc, out, err))
    finally:
        with lock:
            leftover = list(active_procs)
        for proc in leftover:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()

    if failures:
        for unit, rc, out, err in failures:
            print(f"\n--- [FAIL {unit.label} rc={rc}] ---", flush=True)
            print(out[-3000:], flush=True)
            if err:
                print(err[-1000:], file=sys.stderr, flush=True)
        raise SystemExit(f"[FAIL] {len(failures)} test unit(s) failed")

    total = time.perf_counter() - t_start
    print(
        f"\nALL EVALUATION GATES PASSED: {total_passed} passed, {total_skipped} skipped in {total:.1f}s",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
