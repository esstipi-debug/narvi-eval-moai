"""Bidirectional reconciliation: compare the two books, lock what differs, hand control back to people.

The comparison itself is `ledger_parity.ledger_findings`. Each finding locks its purchase order
and degrades the autonomy controller to human review; a lock is released only by a signed unlock
that finds the difference gone (`po_locks`).
"""

from __future__ import annotations

from datetime import datetime

from .adapters.port import LedgerReader
from .autonomy import AutonomyController
from .ledger_parity import ReconciliationFinding, ledger_findings
from .subledger import OperationalSubledger
from .wire import ensure_utc


class BidirectionalReconciler:
    """Document-level Subledger <-> External GL parity check (every delta must be zero)."""

    def __init__(
        self,
        *,
        subledger: OperationalSubledger,
        erp: LedgerReader,
        controller: AutonomyController,
    ) -> None:
        self.subledger = subledger
        self.erp = erp
        self.controller = controller

    def reconcile(self, *, now_utc: datetime) -> list[ReconciliationFinding]:
        """Find every difference, lock the purchase orders involved and degrade to human review.

        A difference the ledger's parity policy allows (`blocking` False) is returned with the rest
        but locks nothing: it is reported every run, never dropped.
        """
        now = ensure_utc(now_utc)
        findings = ledger_findings(self.subledger, self.erp)
        blocking = [finding for finding in findings if finding.blocking]
        for finding in blocking:
            self.subledger.lock_po(finding.po_number, f"{finding.kind}:{finding.reference}", finding.delta_minor, now)
        if blocking:
            total_abs_drift = sum(abs(finding.delta_minor) for finding in blocking)
            self.controller.force_degrade_all(f"RECONCILIATION_DRIFT:{total_abs_drift}", now)
        return findings
