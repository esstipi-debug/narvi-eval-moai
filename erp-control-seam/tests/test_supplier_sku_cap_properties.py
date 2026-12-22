"""Hypothesis stateful property tests for rolling per-(supplier_tax_id, sku) T1 caps."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from hypothesis import settings
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule
from hypothesis import strategies as st

from erp_control_seam.wire import LedgerOperation
from stack import SUPPLIER_A, T0, close_stack, make_stack


class SupplierSkuCapMachine(RuleBasedStateMachine):
    """Models multi-PO splitting, approvals, rollbacks, rejections, and rolling 24h windows."""

    CAP_EXP = 200_000
    CAP_QTY = Decimal("200.0000")
    WINDOW_S = 86_400

    def __init__(self) -> None:
        super().__init__()
        self._stack = make_stack(
            None,
            max_loss_minor=2_000_000,
            draft_envelope_max=2_000_000,
            max_supplier_sku_exposure_minor=self.CAP_EXP,
            max_supplier_sku_qty_decimal="200",
            supplier_sku_window_seconds=self.WINDOW_S,
        )
        self._now = T0
        self._po_seq = 0
        self._t1_items: list[tuple[str, str, int, Decimal, float, str]] = []  # key, po, exp, qty, ts, status
        self._queued: list[tuple[str, str]] = []  # rec_id, key

    def teardown(self) -> None:
        close_stack(self._stack)

    @initialize()
    def init_clock(self) -> None:
        self._now = T0

    def _active_totals(self) -> tuple[int, Decimal]:
        cutoff = self._now.timestamp() - self.WINDOW_S
        tot_exp = 0
        tot_qty = Decimal("0.0000")
        for _k, _po, exp, qty, ts, status in self._t1_items:
            if ts > cutoff and status in ("CLEARED", "APPLYING", "APPLIED"):
                tot_exp += exp
                tot_qty += qty
        return tot_exp, tot_qty

    @rule(units=st.integers(min_value=10, max_value=120))
    def submit_draft_po(self, units: int) -> None:
        self._po_seq += 1
        po = f"PO-PROP-{self._po_seq}"
        staged = self._stack["sub"].stage_draft_po_command(
            po_number=po,
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", str(units), 1000)],
        )
        qty_dec = Decimal(f"{units}.0000")
        exp = staged.computed_exposure_minor
        active_exp, active_qty = self._active_totals()
        would_exceed = (active_exp + exp > self.CAP_EXP) or (active_qty + qty_dec > self.CAP_QTY)

        route, res, _verdict = self._stack["queue"].submit(staged, now_utc=self._now)
        if would_exceed:
            assert route == "QUEUED"
            self._queued.append((str(res), staged.idempotency_key))
        else:
            assert route == "STRAIGHT_THROUGH"
            self._t1_items.append((staged.idempotency_key, po, exp, qty_dec, self._now.timestamp(), "CLEARED"))

    @precondition(lambda self: any(x[5] == "CLEARED" for x in self._t1_items))
    @rule(idx=st.integers(min_value=0, max_value=20))
    def execute_cleared(self, idx: int) -> None:
        cleared = [i for i, x in enumerate(self._t1_items) if x[5] == "CLEARED"]
        pos = cleared[idx % len(cleared)]
        key, po, exp, qty, ts, _ = self._t1_items[pos]
        staged = self._stack["sub"].get_po_line(po, "SKU-1")
        assert staged is not None
        row = self._stack["conn"].execute(
            "SELECT record_id, command_json, expires_at_utc FROM pending_items WHERE idempotency_key = ?",
            (key,),
        ).fetchone()
        assert row is not None
        from erp_control_seam.wire import SignedLedgerCommand

        cmd = SignedLedgerCommand.model_validate_json(row[1])
        if self._now.isoformat() >= row[2]:
            return
        out = self._stack["wb"].execute(cmd, now_utc=self._now)
        assert out.applied is True
        self._t1_items[pos] = (key, po, exp, qty, ts, "APPLIED")

    @precondition(lambda self: any(x[5] == "APPLIED" for x in self._t1_items))
    @rule(idx=st.integers(min_value=0, max_value=20))
    def rollback_applied(self, idx: int) -> None:
        applied = [i for i, x in enumerate(self._t1_items) if x[5] == "APPLIED"]
        pos = applied[idx % len(applied)]
        key, po, exp, qty, ts, _ = self._t1_items[pos]
        self._stack["wb"].rollback_draft(key, reason="PROP_TEST_ROLLBACK", now_utc=self._now)
        self._t1_items[pos] = (key, po, exp, qty, ts, "ROLLED_BACK")

    @rule(hours=st.floats(min_value=0.1, max_value=14.0))
    def advance_time(self, hours: float) -> None:
        self._now = self._now + timedelta(hours=hours)

    @invariant()
    def active_cap_never_exceeded(self) -> None:
        active_exp, active_qty = self._active_totals()
        assert active_exp <= self.CAP_EXP
        assert active_qty <= self.CAP_QTY
        assert self._stack["ctrl"].get_tier(LedgerOperation.CREATE_DRAFT_PO) == "T1"


TestSupplierSkuCapMachine = SupplierSkuCapMachine.TestCase
TestSupplierSkuCapMachine.settings = settings(max_examples=1000, stateful_step_count=15, deadline=None)
