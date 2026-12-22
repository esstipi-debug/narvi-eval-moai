"""Every refusal, alert and finding code the adapters can produce is asserted somewhere in tests/.

The sweep the audit closure did by hand (audit closure §9), done by a test for `adapters/`
and for the codes the connector work added to the core: a code that appears in the source and in
no test is a promise nobody checks.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ADAPTERS = ROOT / "src" / "erp_control_seam" / "adapters"
TESTS = ROOT / "tests"

# Any string literal written like a code: UPPER_SNAKE with at least one underscore.
_CODE_LITERAL = re.compile(r"\"([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\"")
# Literals that look like codes but name how a binding was made, not an outcome anyone acts on.
NOT_OUTCOMES = {"FOUND_IN_LEDGER", "MARKED_IN_LEDGER"}
# Codes the connector work added outside adapters/: coordinator, subledger, ledger parity.
CORE_CODES = {
    "RECOVERY_BEFORE_LEDGER_TIMEOUT",
    "ADOPTED_BEYOND_LIMITS",
    "PO_NOT_BILLABLE",
    "DUPLICATE_ORIGIN",
    "ROUNDING_TOLERATED",
    "LEDGER_TOTALS_INCONSISTENT",
    "EXTERNAL_TAX_EDIT",
    "T1_ENVELOPE_CUMULATIVE_CAP_EXCEEDED",
    "SOD_INITIATOR_REQUIRED",
    "SOD_SELF_APPROVAL_FORBIDDEN",
    "SOD_OVERRIDE_OWNER_ONLY",
}


def _codes_in_source() -> set[str]:
    codes: set[str] = set()
    for path in ADAPTERS.rglob("*.py"):
        codes |= set(_CODE_LITERAL.findall(path.read_text(encoding="utf-8")))
    return (codes - NOT_OUTCOMES) | CORE_CODES


def _test_text() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8") for path in TESTS.rglob("*.py") if path.name != Path(__file__).name
    )


def test_the_sweep_finds_codes_at_all() -> None:
    assert {"MASTER_DATA_UNMAPPED", "ERP_RATE_LIMITED", "AMOUNT_PRECISION_EXCEEDED"} <= _codes_in_source()


def test_every_code_the_adapters_can_produce_is_asserted_in_a_test() -> None:
    tests = _test_text()
    unasserted = sorted(code for code in _codes_in_source() if code not in tests)
    assert unasserted == [], f"codes no test mentions: {unasserted}"
