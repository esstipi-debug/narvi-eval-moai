"""Purchase order: immutable dataclass + state machine (capability M8).

Turns an approved replenishment/award decision into a PO that moves through a guarded
lifecycle. Transitions are validated (invalid moves raise ``POError``) and return a
new object (immutable, matching the repo's no-mutation style). Issuing/receiving are
the consequential steps the safe-staging writeback plane gates in production.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from nosilo_core.state_machine import (
    InvalidStateTransitionError,
    StateMachineSpec,
    StateSnapshot,
)

DRAFT = "draft"
APPROVED = "approved"
ISSUED = "issued"
RECEIVED = "received"
CANCELLED = "cancelled"

VALID_PO_STATUSES = (DRAFT, APPROVED, ISSUED, RECEIVED, CANCELLED)

PO_MACHINE = StateMachineSpec(
    name="purchase_order",
    states=VALID_PO_STATUSES,
    initial=DRAFT,
    transitions={
        DRAFT: (APPROVED, CANCELLED),
        APPROVED: (ISSUED, CANCELLED),
        ISSUED: (RECEIVED,),
        RECEIVED: (),
        CANCELLED: (),
    },
    terminal=frozenset({RECEIVED, CANCELLED}),
    actions={
        "approve": ((DRAFT,), APPROVED),
        "issue": ((APPROVED,), ISSUED),
        "receive": ((ISSUED,), RECEIVED),
        "cancel": ((DRAFT, APPROVED), CANCELLED),
    },
)

# Retained for backward compatibility with any external reader inspecting _TRANSITIONS.
_TRANSITIONS = {
    "approve": (DRAFT, APPROVED),
    "issue": (APPROVED, ISSUED),
    "receive": (ISSUED, RECEIVED),
    "cancel": ({DRAFT, APPROVED}, CANCELLED),
}


class POError(Exception):
    """Raised on an invalid PO state or lifecycle transition."""


@dataclass(frozen=True)
class POLine:
    product_id: str
    qty: float
    unit_price: float

    @property
    def line_total(self) -> float:
        return self.qty * self.unit_price


@dataclass(frozen=True)
class PurchaseOrder:
    po_number: str
    supplier: str
    lines: tuple[POLine, ...]
    status: str

    def __post_init__(self) -> None:
        try:
            PO_MACHINE.validate_state(self.status)
        except InvalidStateTransitionError as exc:
            raise POError(f"invalid PO status: {self.status!r}") from exc

    @property
    def total(self) -> float:
        return sum(line.line_total for line in self.lines)

    def lifecycle(self) -> StateSnapshot:
        """Return canonical machine-readable lifecycle snapshot for UX/DX/AX."""
        return PO_MACHINE.snapshot(self.status)


def draft_po(po_number: str, supplier: str, lines: list[POLine]) -> PurchaseOrder:
    """Create a PO in DRAFT status."""
    return PurchaseOrder(po_number=po_number, supplier=supplier, lines=tuple(lines), status=DRAFT)


def transition(po: PurchaseOrder, action: str) -> PurchaseOrder:
    """Apply a lifecycle action, returning a new PO. Raises POError if invalid."""
    try:
        next_state = PO_MACHINE.apply_action(po.status, action, entity_id=po.po_number)
    except InvalidStateTransitionError as exc:
        if exc.action is not None and action not in PO_MACHINE.actions:
            raise POError(f"unknown action: {action}") from exc
        raise POError(f"cannot '{action}' a PO in status '{po.status}'") from exc
    return replace(po, status=next_state)
