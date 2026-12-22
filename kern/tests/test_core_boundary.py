"""The dependency direction between ``nosilo_core`` and the domain, enforced.

``nosilo_core`` is the domain-agnostic control plane; ``src`` / ``scm_agent`` /
``jobs`` / ``webapp`` are the supply-chain domain built on top of it. The whole
point of the split is that a *second* domain pack can reuse the core without
inheriting SCM — and that only holds while the arrow points one way.

Nothing about that is self-enforcing: one convenient ``from src.forecasting
import ...`` inside the core silently re-couples the two, and the next domain
pack quietly becomes impossible. These tests are the thing that makes the
extraction stick, so they are deliberately strict and explain the fix when they
fail rather than just asserting False.

They walk the AST rather than grepping the source, so a lazy import buried
inside a function body is caught exactly like a top-level one.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

CORE = Path(__file__).resolve().parent.parent / "nosilo_core"

#: Packages that constitute "the domain". The core may not import any of them.
DOMAIN_PACKAGES = frozenset({"src", "scm_agent", "jobs", "webapp", "examples", "warehouse"})

#: Third-party distributions the core is allowed to touch. Kept tiny on purpose:
#: the core should stay liftable into its own package with a near-empty install.
#: ``anthropic`` is imported lazily inside ``llm.ClaudeProvider`` and the module
#: degrades to ``RulesFallback`` without it, so it is optional in practice.
#: ``cryptography`` is imported lazily inside ``approver_keys`` and ``writeback``
#: for Ed25519 approval verification; HMAC mode needs nothing outside stdlib.
ALLOWED_THIRD_PARTY = frozenset({"anthropic", "cryptography"})

#: Every source file in the core, subpackages included. ``rglob`` rather than
#: ``glob``: a boundary check that only walks the top level stops guarding the
#: moment someone adds a subpackage, which is exactly when it matters most.
CORE_MODULES = sorted(p for p in CORE.rglob("*.py") if p != CORE / "__init__.py")


def _module_id(path: Path) -> str:
    """Stable pytest id; bare filenames collide once subpackages exist."""
    return path.relative_to(CORE).as_posix()


def _imported_roots(path: Path) -> set[str]:
    """Every top-level package name imported by ``path``, at any nesting depth.

    Relative imports (``from .guided import ...``) are intentionally skipped:
    they are internal to the core and are what we *want* it to use.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            roots.add(node.module.split(".")[0])
    return roots


@pytest.mark.parametrize("module", CORE_MODULES, ids=_module_id)
def test_core_never_imports_the_domain(module: Path) -> None:
    """nosilo_core must not depend on src / scm_agent / jobs / webapp."""
    offenders = sorted(_imported_roots(module) & DOMAIN_PACKAGES)
    assert not offenders, (
        f"nosilo_core/{_module_id(module)} imports domain package(s) {offenders}.\n"
        "The core is domain-agnostic by contract: a second domain pack "
        "(source-to-pay, order-to-cash, ...) must be able to reuse it without "
        "inheriting supply chain.\n"
        "If the core genuinely needs this, the thing you are adding is domain "
        "logic and belongs in the domain package instead - or the core needs a "
        "protocol the domain implements, injected by the caller."
    )


@pytest.mark.parametrize("module", CORE_MODULES, ids=_module_id)
def test_core_dependencies_stay_stdlib(module: Path) -> None:
    """The core stays stdlib-only apart from an explicit, tiny allowlist."""
    stdlib = set(sys.stdlib_module_names)
    third_party = sorted(_imported_roots(module) - stdlib - ALLOWED_THIRD_PARTY - DOMAIN_PACKAGES)
    assert not third_party, (
        f"nosilo_core/{_module_id(module)} pulls in third-party package(s) {third_party}.\n"
        f"The core's dependency surface is deliberately {sorted(ALLOWED_THIRD_PARTY)} plus stdlib "
        "so it stays liftable into its own distribution.\n"
        "Add it to ALLOWED_THIRD_PARTY here only if the core truly cannot work "
        "without it; otherwise inject it from the domain side."
    )


@pytest.mark.parametrize("module", CORE_MODULES, ids=_module_id)
def test_core_has_no_dynamic_domain_imports(module: Path) -> None:
    """AST checks miss ``import_module("src.x")`` / ``sys.modules["src.x"]``."""
    source = module.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(module))
    offenders = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.split(".")[0] in DOMAIN_PACKAGES
        and (node.value in DOMAIN_PACKAGES or "." in node.value)
    }
    assert not offenders, (
        f"nosilo_core/{_module_id(module)} references domain module path(s) "
        f"{sorted(offenders)} as a string - a dynamic import escapes the AST check "
        "above but re-couples the core just the same."
    )


def test_every_core_module_is_exported() -> None:
    """``nosilo_core.__all__`` stays in step with the files on disk.

    Cheap guard against a module being added to the core without anyone
    deciding it belongs there.
    """
    import nosilo_core

    # Top-level surface only: a bare module contributes its stem, a subpackage
    # contributes its directory name (its internals are its own business).
    on_disk = {p.stem for p in CORE.glob("*.py") if p.name != "__init__.py"}
    on_disk |= {d.name for d in CORE.iterdir() if d.is_dir() and (d / "__init__.py").exists()}
    exported = set(nosilo_core.__all__)
    assert on_disk == exported, (
        f"nosilo_core/ has {sorted(on_disk - exported)} not listed in __all__ and "
        f"{sorted(exported - on_disk)} listed but missing on disk.\n"
        "Adding a module to the core is an architectural decision - make it explicit."
    )


# ---------------------------------------------------------------------------
# AST taint-flow and quarantine isolation checks
# ---------------------------------------------------------------------------

_ROOT = CORE.parent
_QUARANTINE_FORBIDDEN_IMPORTS = frozenset(
    {
        "writeback",
        "nosilo_core.writeback",
        "registry",
        "nosilo_core.registry",
        "subprocess",
        "socket",
        "llm",
        "nosilo_core.llm",
        "anthropic",
    }
)
_SOLVER_FORBIDDEN_IMPORTS = frozenset(
    {
        "nosilo_core.llm",
        "anthropic",
        "src.voice.doc_reader",
    }
)
_PURE_NUMERIC_SOLVERS = (
    "src/inventory.py",
    "src/eoq.py",
    "src/policies.py",
    "src/safety_stock.py",
    "src/pricing_guardrails.py",
    "src/trunk/dag.py",
    "src/forecasting.py",
)


def _resolved_imports(path: Path) -> set[str]:
    """Return dotted import targets in ``path`` with relative imports resolved."""
    rel = path.relative_to(_ROOT)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    package = ".".join(parts[:-1]) if len(parts) > 1 else ""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".") if package else []
                prefix = base[: len(base) - (node.level - 1)]
                mod = ".".join([*prefix, *([node.module] if node.module else [])])
            else:
                mod = node.module or ""
            if mod:
                targets.add(mod)
                targets.update(f"{mod}.{alias.name}" for alias in node.names)
    return targets


def _find_unpromoted_tainted_stage_calls(tree: ast.AST) -> list[str]:
    """Static AST check: flag unpromoted TaintedValue flowing into writeback.stage()."""
    tainted_vars: set[str] = set()
    violations: list[str] = []

    def _is_call_named(node: ast.AST, names: set[str]) -> bool:
        if not isinstance(node, ast.Call):
            return False
        fn = node.func
        if isinstance(fn, ast.Name):
            return fn.id in names
        if isinstance(fn, ast.Attribute):
            return fn.attr in names
        return False

    def _expr_has_taint(node: ast.AST) -> bool:
        if _is_call_named(node, {"TaintedValue"}):
            return True
        for child in ast.walk(node):
            if isinstance(child, ast.Name) and child.id in tainted_vars:
                return True
            if _is_call_named(child, {"TaintedValue"}):
                return True
        return False

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            rhs = node.value
            if _is_call_named(rhs, {"promote"}):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        tainted_vars.discard(target.id)
            elif _expr_has_taint(rhs):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        tainted_vars.add(target.id)

    for node in ast.walk(tree):
        if _is_call_named(node, {"stage"}):
            assert isinstance(node, ast.Call)
            args = list(node.args) + [kw.value for kw in node.keywords]
            if any(_expr_has_taint(arg) for arg in args):
                violations.append(f"line {node.lineno}: unpromoted TaintedValue passed to stage()")
    return violations


def test_quarantine_module_isolation_ast() -> None:
    """nosilo_core/quarantine.py never imports writeback, registry, subprocess, os.system, or socket."""
    qpath = CORE / "quarantine.py"
    assert qpath.is_file()
    source = qpath.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(qpath))
    targets = _resolved_imports(qpath)

    forbidden_hits = sorted(
        t for t in targets if any(t == bad or t.startswith(bad + ".") for bad in _QUARANTINE_FORBIDDEN_IMPORTS)
    )
    assert not forbidden_hits, f"quarantine.py imported forbidden module(s): {forbidden_hits}"
    assert "os" not in targets and not any(t.startswith("os.") for t in targets), (
        "quarantine.py must not import os"
    )

    os_system_calls = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "system"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "os"
    ]
    assert not os_system_calls, f"quarantine.py calls os.system at line(s) {os_system_calls}"

    dynamic_hits = sorted(
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and any(node.value == bad or node.value.startswith(bad + ".") for bad in _QUARANTINE_FORBIDDEN_IMPORTS)
    )
    assert not dynamic_hits, f"quarantine.py references forbidden import string(s): {dynamic_hits}"


@pytest.mark.parametrize(
    "rel_path",
    [p for p in _PURE_NUMERIC_SOLVERS if (_ROOT / p).is_file()],
)
def test_pure_numeric_solvers_never_import_llm_or_doc_reader_or_stage_unpromoted_taint(
    rel_path: str,
) -> None:
    """Pure numeric solvers stay isolated from LLMs, doc_reader, and unpromoted writeback staging."""
    path = _ROOT / rel_path
    targets = _resolved_imports(path)
    bad_imports = sorted(
        t for t in targets if any(t == bad or t.startswith(bad + ".") for bad in _SOLVER_FORBIDDEN_IMPORTS)
    )
    assert not bad_imports, f"{rel_path} imports forbidden LLM/reader module(s): {bad_imports}"

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    violations = _find_unpromoted_tainted_stage_calls(tree)
    assert not violations, f"{rel_path} passes unpromoted taint to writeback.stage: {violations}"


def test_ast_taint_flow_detector_catches_unpromoted_stage_and_allows_promoted() -> None:
    """Positive/negative control for the static AST taint-flow analyzer."""
    unsafe_tree = ast.parse(
        "tv = TaintedValue(10, prov)\n"
        "writeback.stage(store, 'erp', {'SKU-1': {'qty': tv}}, risk_tier='reversible', idempotency_key='k1')\n"
    )
    assert _find_unpromoted_tainted_stage_calls(unsafe_tree)

    safe_tree = ast.parse(
        "tv = TaintedValue(10, prov)\n"
        "tv = promote(tv, actor='alice', reason='checked')\n"
        "writeback.stage(store, 'erp', {'SKU-1': {'qty': tv}}, risk_tier='reversible', idempotency_key='k1')\n"
    )
    assert _find_unpromoted_tainted_stage_calls(safe_tree) == []
