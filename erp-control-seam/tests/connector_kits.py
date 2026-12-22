"""Ledger kits: one per ledger the contract suite runs against.

A kit builds the ledger for `make_stack` and plays everything that happens outside the seam: a
response lost after the commit, a write cut in flight that lands later, a definite refusal, a read
that fails, and an accountant working directly in the ledger. For the ERP double it drives the
double itself; for a connector it drives the fake ERP server behind it (`tests/fakes/`).

`documents_for` counts what the ledger itself holds for an origin, not what the connector believes,
so a duplicate the connector cannot see still shows.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from erp_control_seam.adapters.port import ExternalLedgerPort, LedgerReadError
from erp_control_seam.erp_double import SimulatedExternalERP
from erp_control_seam.wire import SignedLedgerCommand

from fakes.business_central import BusinessCentralKit
from fakes.netsuite import NetSuiteKit
from fakes.quickbooks import QuickBooksKit
from fakes.xero import XeroKit


class LedgerKit(Protocol):
    name: str

    def make_erp(self, db: Path | str) -> ExternalLedgerPort: ...

    def lose_next_response(self) -> None: ...

    def stall_next_write(self) -> None: ...

    def land_stalled_write(self) -> None: ...

    def refuse_next_write(self, cmd: SignedLedgerCommand) -> None: ...

    def fail_next_read(self) -> None: ...

    def documents_for(self, origin_ref: str) -> int: ...

    def void(self, external_id: str) -> None: ...

    def repost(self, external_id: str) -> None: ...

    def edit_amount(self, external_id: str, amount_minor: int) -> None: ...

    def move_to_po(self, external_id: str, po_number: str) -> None: ...

    def loose_entry(self, po_number: str, amount_minor: int) -> str: ...


class SimulatedKit:
    """The ERP double, driven directly: the reference every connector is held to."""

    name = "simulated"

    def __init__(self) -> None:
        self.erp: SimulatedExternalERP | None = None

    def make_erp(self, db: Path | str) -> SimulatedExternalERP:
        self.erp = SimulatedExternalERP(db)
        return self.erp

    @property
    def _erp(self) -> SimulatedExternalERP:
        if self.erp is None:
            raise AssertionError("make_erp was not called")
        return self.erp

    def lose_next_response(self) -> None:
        self._erp.fail_after_commit_once = True

    def stall_next_write(self) -> None:
        self._erp.stall_before_commit_once = True

    def land_stalled_write(self) -> None:
        self._erp.complete_stalled_write()

    def refuse_next_write(self, cmd: SignedLedgerCommand) -> None:
        self._erp.fence_origin(cmd.erp_external_ref, 10**9)

    def fail_next_read(self) -> None:
        erp, fired = self._erp, []

        def unreachable_once(origin_ref: str):
            if not fired:
                fired.append(origin_ref)
                raise LedgerReadError(f"ledger unreachable while reading {origin_ref}")
            return SimulatedExternalERP.find_by_origin(erp, origin_ref)

        erp.find_by_origin = unreachable_once

    def documents_for(self, origin_ref: str) -> int:
        return self._erp.count_by_origin(origin_ref)

    def void(self, external_id: str) -> None:
        self._erp.manual_accountant_void(external_id)

    def repost(self, external_id: str) -> None:
        self._erp.manual_accountant_repost(external_id)

    def edit_amount(self, external_id: str, amount_minor: int) -> None:
        self._erp.manual_accountant_edit_amount(external_id, amount_minor)

    def move_to_po(self, external_id: str, po_number: str) -> None:
        self._erp.manual_accountant_reassign_po(external_id, po_number)

    def loose_entry(self, po_number: str, amount_minor: int) -> str:
        return self._erp.manual_accountant_gl_entry(po_number, amount_minor)


KITS: dict[str, Callable[[], LedgerKit]] = {
    "simulated": SimulatedKit,
    "netsuite": NetSuiteKit,
    "business_central": BusinessCentralKit,
    "xero": XeroKit,
    "quickbooks": QuickBooksKit,
}
