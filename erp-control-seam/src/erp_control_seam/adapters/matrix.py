"""The connector capability matrix, rendered from the code, so docs/ERP_CONNECTORS_MATRIX.md cannot drift.

`render_capability_table` and `render_gap_list` turn every connector's `ConnectorCapabilities` into
Markdown. tests/test_connector_matrix.py checks that the document holds exactly what they render.
"""

from __future__ import annotations

import importlib
from collections.abc import Sequence

from .port import ConnectorCapabilities

# (module, attribute) of every connector's capability template, in the order the matrix shows them.
CONNECTORS = (
    ("erp_control_seam.erp_double", "SIMULATED_CAPABILITIES"),
    ("erp_control_seam.adapters.live.netsuite", "NETSUITE_CAPABILITIES"),
    ("erp_control_seam.adapters.live.business_central", "BUSINESS_CENTRAL_CAPABILITIES"),
    ("erp_control_seam.adapters.live.xero", "XERO_CAPABILITIES"),
    ("erp_control_seam.adapters.live.quickbooks", "QUICKBOOKS_CAPABILITIES"),
)
ROWS = (
    ("Native fencing token", "supports_native_fencing"),
    ("Unique origin key the ERP enforces", "supports_unique_origin_key"),
    ("Retry idempotency key", "supports_retry_idempotency_key"),
    ("Optimistic version check (ETag, SyncToken)", "supports_optimistic_etag"),
    ("Draft PO can be deleted", "supports_draft_delete"),
    ("Bill can land pending approval", "supports_bill_staging"),
    ("Bill carries a native PO link", "supports_native_po_link"),
)
BEGIN, END = "<!-- capabilities:begin -->", "<!-- capabilities:end -->"


def known_connectors() -> list[ConnectorCapabilities]:
    """Every ledger's capability template; a connector that is missing is an error, not a shorter table."""
    return [getattr(importlib.import_module(module), attribute) for module, attribute in CONNECTORS]


def _cell(value: object) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def _recovery_age(caps: ConnectorCapabilities) -> str:
    if caps.supports_native_fencing:
        return "0 (fences natively)"
    if caps.processing_ceiling_seconds is not None:
        return f"above {caps.processing_ceiling_seconds:g} s (documented ceiling)"
    return "set per instance, above 0 (no ceiling documented)"


def render_capability_table(capabilities: Sequence[ConnectorCapabilities]) -> str:
    header = "| | " + " | ".join(caps.connector for caps in capabilities) + " |"
    rule = "|---|" + "---|" * len(capabilities)
    rows = [f"| {label} | " + " | ".join(_cell(getattr(caps, name)) for caps in capabilities) + " |" for label, name
            in ROWS]  # fmt: skip
    ages = " | ".join(_recovery_age(caps) for caps in capabilities)
    verification = " | ".join(caps.verification for caps in capabilities)
    return "\n".join(
        [header, rule, *rows, f"| Minimum recovery age | {ages} |", f"| Verified against | {verification} |"]
    )


def render_gap_list(capabilities: Sequence[ConnectorCapabilities]) -> str:
    blocks = []
    for caps in capabilities:
        lines = [f"**{caps.connector}** — tax and rounding: {caps.tax_and_rounding_model}", ""]
        lines += [f"- `{gap.split(':', 1)[0]}`:{gap.split(':', 1)[1]}" for gap in caps.known_gaps]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def render_block(capabilities: Sequence[ConnectorCapabilities]) -> str:
    """What goes between the markers in the document: the table, then every connector's gaps."""
    return "\n".join(
        [BEGIN, render_capability_table(capabilities), "", "### Known gaps, as each connector declares them", "",
         render_gap_list(capabilities), END]
    )  # fmt: skip
