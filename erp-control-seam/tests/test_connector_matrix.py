"""docs/ERP_CONNECTORS_MATRIX.md holds exactly the capability table and gap list the code renders."""

from __future__ import annotations

from pathlib import Path

from erp_control_seam.adapters.matrix import BEGIN, END, known_connectors, render_block

DOC = Path(__file__).resolve().parent.parent / "docs" / "ERP_CONNECTORS_MATRIX.md"


def test_the_matrix_in_the_document_is_the_one_the_code_renders() -> None:
    text = DOC.read_text(encoding="utf-8")
    start, end = text.index(BEGIN), text.index(END) + len(END)
    assert text[start:end] == render_block(known_connectors()), (
        "regenerate with: python -c \"from erp_control_seam.adapters.matrix import *; "
        'print(render_block(known_connectors()))"'
    )


def test_every_connector_present_in_the_code_is_in_the_matrix() -> None:
    names = [caps.connector for caps in known_connectors()]
    assert names == ["simulated", "netsuite", "business_central", "xero", "quickbooks"]
    header = DOC.read_text(encoding="utf-8").split(BEGIN, 1)[1].splitlines()[1]
    assert all(f" {name} " in header for name in names)


def test_every_connector_in_the_matrix_has_its_own_section() -> None:
    sections = DOC.read_text(encoding="utf-8").split("## Per ERP", 1)[1]
    assert all(f"(`{caps.connector}`)" in sections for caps in known_connectors())
