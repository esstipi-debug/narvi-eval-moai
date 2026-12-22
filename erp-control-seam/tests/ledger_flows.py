"""Flows the connector tests share: a PO made through the ledger, its receipt, a signed bill, a recovery sweep."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from erp_control_seam.adapters.port import WritebackExecutionError
from erp_control_seam.wire import SignedLedgerCommand

from stack import SUPPLIER_A, T0, Stack, approve, invoice_proposal

LINES = (("SKU-1", "10", 1000),)
NOTHING = {"recovered_applied": 0, "reopened_pending": 0, "expired": 0}


def code(action) -> str:
    with pytest.raises(WritebackExecutionError) as refusal:
        action()
    return refusal.value.code


def draft(
    s: Stack, po: str, when: datetime = T0, lines: tuple[tuple[str, str, int], ...] = LINES
) -> SignedLedgerCommand:
    """A draft PO cleared unattended under the Charter (T1)."""
    staged = s["sub"].stage_draft_po_command(
        po_number=po, supplier_tax_id=SUPPLIER_A, lines=[(sku, "EA", qty, price) for sku, qty, price in lines]
    )
    route, command, _ = s["queue"].submit(staged, now_utc=when)
    assert route == "STRAIGHT_THROUGH"
    return command


def open_po(
    s: Stack,
    po: str,
    when: datetime = T0,
    lines: tuple[tuple[str, str, int], ...] = LINES,
    received: str | None = None,
) -> None:
    """The PO is created in the ledger through the seam; then its goods are received and released (103, 105)."""
    s["wb"].execute(draft(s, po, when, lines), now_utc=when)
    for sku, ordered, _ in lines:
        for movement in ("103", "105"):
            s["sub"].record_movement(
                event_id=f"{po}-{sku}-{movement}",
                po_number=po,
                delivery_id=f"D-{po}",
                sku=sku,
                uom_code="EA",
                movement_code=movement,
                qty_decimal=received or ordered,
                ts_utc=when,
            )


def approved_bill(
    s: Stack,
    po: str,
    minutes: int = 0,
    *,
    qty: str = "10",
    price: int = 1000,
    lines: tuple[tuple[str, str, int], ...] = LINES,
    received: str | None = None,
) -> tuple[SignedLedgerCommand, datetime]:
    """Open `po` through the ledger, receive it, and have the CFO sign its bill; returns the command and when."""
    when = T0 + timedelta(minutes=minutes)
    open_po(s, po, when, lines, received)
    staged = s["sub"].stage_three_way_match(invoice_proposal(po, f"INV-{po}", qty, price=price))
    _, command, t_sign, _ = approve(s, staged, when)
    return command, t_sign


def recover(s: Stack, after: datetime) -> dict[str, int]:
    """A sweep once the item is older than both the usual 60 s and what the ledger declares."""
    age = max(60.0, s["erp"].capabilities.min_recovery_age_seconds)
    return s["wb"].recover_stale_applying(
        s["erp"].find_by_origin, now_utc=after + timedelta(seconds=age + 1), stale_after_seconds=age
    )


def books(s: Stack, command: SignedLedgerCommand) -> tuple[str | None, str]:
    return s["sub"].bill_status(command.idempotency_key), s["queue"].get_status(command.queue_record_id)
