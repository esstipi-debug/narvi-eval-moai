"""Model-based fuzzer for the control seam: one world, many small actions, invariants after each one.

`SeamWorld` drives the real components (in-memory SQLite) the way a buyer, a dock crew, an
approver, an accountant, a crashing worker and an attacker would, in any order. An action returns
True when it really exercised the system (a state change, or an attack the system had to refuse)
and False when its precondition was not met and nothing was called.

After every action `check_invariants` verifies, without ever switching any of them off:
  1. one ledger document per origin, and every applied audit entry has its document (and back);
  2. mass conservation and the ordered cap on every PO line;
  3. nothing billed beyond what was released, counting bills still in flight, and never two live
     bills with the same supplier and invoice number;
  4. subledger and ledger disagree exactly where an accountant fault is still open, nowhere else;
  5. the SQL audit over the live tables finds no fact without its proof;
  6. a vetoed item never reaches the ledger;
  7. autonomy only comes back through a signed re-arm;
  8. the quarantine floor holds no more than its capacity plus the signed overflows.
"""

from __future__ import annotations

import random
from collections import Counter
from datetime import timedelta
from decimal import Decimal

from erp_control_seam.autonomy import sign_promotion
from erp_control_seam.charter import TIER_T1, GovernanceError
from erp_control_seam.erp_double import SimulatedTimeoutAfterCommit, SimulatedTimeoutInFlight, WritebackExecutionError
from erp_control_seam.governance import sign_human_approval, sign_reject, sign_unlock
from erp_control_seam.ledger_parity import ledger_findings
from erp_control_seam.site_edge import SiteGuardrailError, sign_break_glass
from erp_control_seam.sql_audit import run_control_plane_sql_audit
from erp_control_seam.subledger import BILL_POSTED, PO_OPEN, StagedOperationProposal, SubledgerInvariantError
from erp_control_seam.wire import (
    DISCREPANCY_HOLD,
    READY_FOR_SERVER_105,
    LedgerOperation,
    Return124Payload,
    ScrapPayload,
    SignedLedgerCommand,
    SiteEventType,
)

from fuzz_attacks import AttackerMixin
from stack import SUPPLIER_A, T0, blind_count, close_stack, device_event, invoice_proposal, make_stack

DRAFT = LedgerOperation.CREATE_DRAFT_PO
REJECTIONS = (WritebackExecutionError, GovernanceError, SiteGuardrailError, SubledgerInvariantError)
SKUS = {"SKU-1": (1000, 500), "SKU-2": (2000, 750)}  # sku -> (unit price, unit weight in grams)
MIN_REVIEW_SECONDS = 5
# A cleared command may still be refused for honest reasons by the time a worker picks it up.
HONEST_EXECUTION_REFUSALS = {
    "APPROVAL_EXPIRED",
    "PO_RECONCILIATION_LOCKED",
    "TOCTOU_OVERBILLING_REJECTED",
    "PO_NOT_OPEN",
}
ACTION_WEIGHTS = {
    "create_draft_po": 8,
    "site_arrival": 10,
    "site_admit_waiting": 3,
    "site_remove": 5,
    "site_count": 12,
    "site_new_challenge": 5,
    "site_drain": 12,
    "site_toggle_link": 2,
    "site_depart": 3,
    "stage_bill": 12,
    "approve": 12,
    "reject": 2,
    "execute_cleared": 5,
    "recover": 5,
    "rollback_draft": 1,
    "accountant_fault": 2,
    "reconcile": 3,
    "repair_and_unlock": 3,
    "pressure": 2,
    "rearm": 2,
    "tired_reviewer": 1,
    "attack": 8,
}


class SeamWorld(AttackerMixin):
    """The system under test plus what a careful observer would remember about it."""

    def __init__(self, metrics: Counter) -> None:
        self.s = make_stack(
            None,
            quarantine_capacity=2,
            max_loss_minor=2_000_000,
            draft_envelope_max=400_000,
            bill_envelope_max=1_000_000,
        )
        self.m = metrics
        self.rng = random.Random(0)
        self.now = T0
        self._serial = 0
        self.po_lines: dict[str, dict[str, tuple[int, int]]] = {}  # po -> sku -> (ordered, price)
        self.staged_by_key: dict[str, StagedOperationProposal] = {}
        self.pending: dict[str, StagedOperationProposal] = {}  # queue record -> waiting for a human
        self.held: dict[str, StagedOperationProposal] = {}  # queue record -> T1 on hold
        self.cleared: list[SignedLedgerCommand] = []
        self.in_flight: list[SignedLedgerCommand] = []
        self.stalled: SignedLedgerCommand | None = None
        self.applied_drafts: dict[str, SignedLedgerCommand] = {}
        self.applied_bills: list[SignedLedgerCommand] = []
        self.rolled_back: list[SignedLedgerCommand] = []
        self.deliveries: dict[str, dict] = {}
        self.faults: list[dict] = []
        self.locked: set[str] = set()
        self.spent_permit = None
        self.lazy_reviewer = False
        self._rearmed = False
        self._was_t1 = self.s["ctrl"].get_tier(DRAFT) == TIER_T1
        self._was_paused = self.s["ctrl"].t1_paused

    def close(self) -> None:
        close_stack(self.s)

    # -- driver ---------------------------------------------------------------------------------

    def step(self, name: str, rng: random.Random) -> bool:
        self.rng = rng
        self.now += timedelta(seconds=rng.randint(1, 15))
        self._rearmed = False
        effective = bool(getattr(self, name)())
        self.check_invariants()
        self.m["invariant_checks"] += 1
        self.m["effective_transitions" if effective else "no_ops"] += 1
        return effective

    def _id(self, prefix: str) -> str:
        self._serial += 1
        return f"{prefix}-{self._serial:05d}"

    def _tick(self, seconds: float = 1.0) -> None:
        self.now += timedelta(seconds=seconds)

    def _blocked(self, action, expected: set[str], what: str) -> bool:
        """Run something the system must refuse; anything else is a successful attack."""
        try:
            action()
        except REJECTIONS as refusal:
            if refusal.code not in expected:
                raise AssertionError(f"{what}: refused with {refusal.code}, expected {sorted(expected)}") from refusal
            self.m["attacks_blocked"] += 1
            return True
        raise AssertionError(f"ATTACK SUCCEEDED: {what}")

    # -- buying, routing and execution ----------------------------------------------------------------

    def create_draft_po(self) -> bool:
        po = self._id("PO")
        lines = {
            sku: (self.rng.randint(10, 100), SKUS[sku][0])
            for sku in self.rng.sample(sorted(SKUS), self.rng.randint(1, 2))
        }
        staged = self.s["sub"].stage_draft_po_command(
            po_number=po,
            supplier_tax_id=SUPPLIER_A,
            lines=[(sku, "EA", str(qty), price) for sku, (qty, price) in lines.items()],
        )
        self.po_lines[po] = lines
        self._route(staged)
        return True

    def _route(self, staged: StagedOperationProposal) -> None:
        self.staged_by_key[staged.idempotency_key] = staged
        route, target, _ = self.s["queue"].submit(staged, now_utc=self.now)
        if route == "STRAIGHT_THROUGH":
            self._execute(target)
        elif route == "HELD":
            self.held[target] = staged
        elif route == "QUEUED":
            self.pending[target] = staged

    def _execute(self, command: SignedLedgerCommand) -> None:
        """A worker executes a cleared command; one time in five the ledger's answer never arrives."""
        erp = self.s["erp"]
        faults = ("none", "lost_response") if self.stalled is not None else ("none", "lost_response", "in_flight")
        fault = self.rng.choices(faults, (8, 1, 1)[: len(faults)])[0]
        erp.fail_after_commit_once, erp.stall_before_commit_once = fault == "lost_response", fault == "in_flight"
        try:
            self.s["wb"].execute(command, now_utc=self.now)
        except (SimulatedTimeoutAfterCommit, SimulatedTimeoutInFlight) as crash:
            self.in_flight.append(command)
            self.stalled = command if isinstance(crash, SimulatedTimeoutInFlight) else self.stalled
            self.m["crashes_injected"] += 1
        except REJECTIONS as refusal:
            if refusal.code not in HONEST_EXECUTION_REFUSALS:
                raise AssertionError(f"honest command refused with {refusal.code}: {refusal}") from refusal
            self.m[f"refused:{refusal.code}"] += 1
        else:
            self._record_applied(command)
        finally:
            erp.fail_after_commit_once = erp.stall_before_commit_once = False

    def _record_applied(self, command: SignedLedgerCommand) -> None:
        if command.operation == DRAFT:
            self.applied_drafts[command.po_number] = command
            return
        self.applied_bills.append(command)
        self.m["bills_posted"] += 1
        self.m["multi_line_bills"] += len(command.lines) > 1

    def execute_cleared(self) -> bool:
        if not self.cleared:
            return False
        self._execute(self.cleared.pop(self.rng.randrange(len(self.cleared))))
        return True

    def recover(self) -> bool:
        """The sweep that resolves writes left in flight; a slow write may land before it or after it."""
        if not self.in_flight:
            return False
        erp = self.s["erp"]
        if self.stalled is not None and self.rng.random() < 0.4:
            erp.complete_stalled_write()
            self.stalled = None
        self._tick(61)
        swept = self.s["wb"].recover_stale_applying(erp.find_by_origin, now_utc=self.now)
        self.m["crashes_recovered"] += sum(swept.values())
        if self.stalled is not None:  # it wakes up after the sweep revoked its token
            try:
                erp.complete_stalled_write()
            except WritebackExecutionError as fenced:
                assert fenced.code == "STALE_FENCING_TOKEN", fenced.code
                self.m["stale_writes_fenced"] += 1
            else:
                raise AssertionError("a writer with a revoked token wrote to the ledger")
            self.stalled = None
        crashed, self.in_flight = self.in_flight, []
        for command in crashed:
            status = self.s["queue"].get_status(command.queue_record_id)
            if status == "APPLIED":
                self._record_applied(command)
            elif status == "PENDING":  # reopened: a human signs again, or the Charter clears it again
                self._route(self.staged_by_key[command.idempotency_key])
        return True

    def rollback_draft(self) -> bool:
        busy = {d["po"] for d in self.deliveries.values()} | self._faulted_pos() | self.locked
        open_drafts = [po for po in sorted(self.applied_drafts) if po not in busy and self._is_open(po)]
        if not open_drafts:
            return False
        command = self.applied_drafts.pop(self.rng.choice(open_drafts))
        self.s["wb"].rollback_draft(command.idempotency_key, reason="COMPRA_DUPLICADA", now_utc=self.now)
        self.rolled_back.append(command)
        return True

    def _is_open(self, po: str) -> bool:
        return self.s["sub"].get_po_status(po) == PO_OPEN

    # -- human review ---------------------------------------------------------------------------------

    def approve(self) -> bool:
        if not self.pending:
            return False
        record_id = self.rng.choice(list(self.pending))  # insertion order: record ids are random
        staged, queue, who = self.pending[record_id], self.s["queue"], self.rng.choice(("cfo", "buyer"))
        queue.open_for_review(record_id, self.s[who].principal_id, now_utc=self.now)
        self._tick(MIN_REVIEW_SECONDS + (0.6 if self.lazy_reviewer else self.rng.uniform(1.0, 30.0)))
        proof = sign_human_approval(
            approver_keypair=self.s[who],
            staged=staged,
            charter_hash_sha256=self.s["charter"].charter_hash(),
            reason_code="REVISADO",
            issued_at_utc=self.now,
        )
        try:
            command = queue.approve_and_build_command(
                record_id, auth_proof=proof, confirmed_exposure_minor=staged.computed_exposure_minor, now_utc=self.now
            )
        except GovernanceError as refusal:  # above the envelope only its owner may sign
            assert refusal.code == "APPROVER_INSUFFICIENT_AUTHORITY", refusal.code
            queue.close_review(record_id, self.s[who].principal_id)
            self.m[f"refused:{refusal.code}"] += 1
            return True
        del self.pending[record_id]
        self.m["human_approvals"] += 1
        if self.rng.random() < 0.75:
            self._execute(command)
        else:
            self.cleared.append(command)
        return True

    def reject(self) -> bool:
        waiting = {**self.pending, **self.held}
        if not waiting:
            return False
        record_id = self.rng.choice(list(waiting))
        staged = waiting[record_id]
        proof = sign_reject(
            approver_keypair=self.s[self.rng.choice(("cfo", "buyer"))],
            record_id=record_id,
            idempotency_key=staged.idempotency_key,
            reason_code="NO_CORRESPONDE",
            issued_at_utc=self.now,
        )
        self.s["queue"].reject(record_id, proof=proof, now_utc=self.now)
        self.pending.pop(record_id, None)
        self.held.pop(record_id, None)
        self.m["signed_rejects"] += 1
        return True

    def tired_reviewer(self) -> bool:
        self.lazy_reviewer = not self.lazy_reviewer  # only changes how the model behaves: not a transition
        return False

    # -- site: dock, quarantine and blind count ---------------------------------------------------------

    def _device(
        self, delivery_id: str, event_type: SiteEventType, payload=None, *, permit=None, tick: bool = True
    ) -> None:
        if tick:
            self._tick()
        po = self.deliveries[delivery_id]["po"]
        event = device_event(self._id("EV"), delivery_id, po, event_type, self.now, payload)
        self.s["site"].ingest_event(event, now_utc=self.now, break_glass=permit)

    def _headroom(self, po: str, sku: str) -> int:
        """What the PO line can still take, minus what open deliveries are already expected to bring."""
        expected_open = sum(
            d["expected"] for d in self.deliveries.values() if (d["po"], d["sku"]) == (po, sku) and d["phase"] != "DONE"
        )
        return int(self.s["sub"].receivable_quantity(po, sku, "EA")) - expected_open

    def site_arrival(self) -> bool:
        lines = [(po, sku) for po in sorted(self.po_lines) if self._is_open(po) for sku in sorted(self.po_lines[po])]
        lines = [line for line in lines if self._headroom(*line) >= 2]
        if not lines:
            return False
        po, sku = self.rng.choice(lines)
        expected = self.rng.randint(2, min(self._headroom(po, sku), 40))
        arrived = expected if self.rng.random() < 0.8 else self.rng.randint(1, expected - 1)
        damaged = self.rng.randint(1, max(1, arrived // 3)) if self.rng.random() < 0.3 else 0
        delivery_id = self._id("DEL")
        self.deliveries[delivery_id] = {
            "po": po,
            "sku": sku,
            "expected": expected,
            "arrived": arrived,
            "damaged": min(damaged, arrived),
            "removed": 0,
            "phase": "YARD",
            "challenge": None,
            "usable": False,
            "awaiting": False,
            "departed": False,
            "wrong_sku_sent": False,
        }
        self._issue_challenge(delivery_id, expected)
        for event_type in (SiteEventType.GATE_ARRIVED, SiteEventType.WEIGHED_IN, SiteEventType.UNLOADING):
            self._device(delivery_id, event_type)
        self._enter_quarantine(delivery_id)
        return True

    def _issue_challenge(self, delivery_id: str, expected: int) -> None:
        d = self.deliveries[delivery_id]
        d["challenge"] = self.s["sub"].issue_blind_challenge(
            challenge_id=self._id("CH"),
            delivery_id=delivery_id,
            po_number=d["po"],
            bin_location="Q-01",
            sku=d["sku"],
            uom_code="EA",
            expected_qty_decimal=str(expected),
            issued_at_utc=self.now,
            expires_at_utc=self.now + timedelta(hours=8),
        )
        d["usable"] = True

    def _enter_quarantine(self, delivery_id: str) -> None:
        site, d = self.s["site"], self.deliveries[delivery_id]
        self._tick()
        permit = None
        if site.quarantine_metrics(incoming=1).break_glass_required:
            if self.rng.random() < 0.4:  # nobody signs: the truck waits at the dock
                try:
                    self._device(delivery_id, SiteEventType.BLOCKED_103, tick=False)
                except SiteGuardrailError as full:
                    assert full.code == "QUARANTINE_FLOOR_OVERFLOW", full.code
                    d["phase"] = "WAITING"
                    self.m["refused:QUARANTINE_FLOOR_OVERFLOW"] += 1
                    return
                raise AssertionError("a full quarantine floor admitted a delivery without a permit")
            permit = sign_break_glass(
                supervisor_keypair=self.s["sup"],
                site_id=site.site_id,
                delivery_id=delivery_id,
                cost_center="CC-OVERFLOW",
                reason_code="PISO_LLENO",
                quarantine_load_at_trigger=site.quarantine_occupancy(),
                quarantine_capacity=site.quarantine_capacity,
                issued_at_utc=self.now,
            )
            self.spent_permit = permit
            self.m["break_glass_used"] += 1
        self._device(delivery_id, SiteEventType.BLOCKED_103, permit=permit, tick=False)
        d["phase"] = "QUARANTINE"

    def _pick(self, condition) -> str | None:
        matching = [delivery_id for delivery_id in sorted(self.deliveries) if condition(self.deliveries[delivery_id])]
        return self.rng.choice(matching) if matching else None

    def site_admit_waiting(self) -> bool:
        delivery_id = self._pick(lambda d: d["phase"] == "WAITING")
        if delivery_id is None:
            return False
        self._enter_quarantine(delivery_id)
        return True

    def site_remove(self) -> bool:
        """A damaged lot leaves blocked stock: back to the carrier (124) or weighed and scrapped (555)."""
        delivery_id = self._pick(lambda d: d["phase"] == "QUARANTINE" and d["damaged"] > 0)
        if delivery_id is None:
            return False
        d = self.deliveries[delivery_id]
        qty, sku = d["damaged"], d["sku"]
        if self.rng.random() < 0.5:
            payload = Return124Payload(
                sku=sku,
                uom_code="EA",
                rejected_decimal=str(qty),
                inspector_badge_id="QA-01",
                carrier_ack_sha256="b" * 64,
            )
            self._device(delivery_id, SiteEventType.RETURN_124, payload)
        else:
            payload = ScrapPayload(
                sku=sku,
                uom_code="EA",
                units_decimal=str(qty),
                scale_measured_grams=qty * SKUS[sku][1],
                operator_badge_id="OP-07",
                reason_code="DAMAGED_IN_TRANSIT",
                photo_sha256="c" * 64,
            )
            self._device(delivery_id, SiteEventType.SCRAP, payload)
        d["damaged"], d["removed"] = 0, d["removed"] + qty
        return True

    def site_count(self) -> bool:
        delivery_id = self._pick(lambda d: d["phase"] == "QUARANTINE" and d["usable"] and not d["awaiting"])
        if delivery_id is None:
            return False
        d = self.deliveries[delivery_id]
        good = d["arrived"] - d["removed"] - d["damaged"]
        counted = good - 1 if good >= 1 and self.rng.random() < 0.15 else good
        pallets = self._split(counted) if counted > 0 else [0]
        payload = blind_count(d["challenge"], [(d["sku"], str(pallet)) for pallet in pallets])
        self._device(delivery_id, SiteEventType.BLIND_COUNT, payload)
        d["usable"], d["awaiting"] = False, True
        self.m["blind_counts"] += 1
        self.m["multi_pallet_counts"] += len(pallets) > 1
        return True

    def _split(self, total: int) -> list[int]:
        """One to three positive parts: several pallets (or invoice lines) of the same SKU."""
        parts = min(total, self.rng.randint(1, 3))
        cuts = sorted(self.rng.sample(range(1, total), parts - 1)) if parts > 1 else []
        return [high - low for low, high in zip([0, *cuts], [*cuts, total], strict=True)]

    def site_new_challenge(self) -> bool:
        """After a hold or an expired challenge the server re-issues one, now expecting what really arrived."""
        delivery_id = self._pick(lambda d: d["phase"] == "QUARANTINE" and not d["usable"] and not d["awaiting"])
        if delivery_id is None:
            return False
        self._issue_challenge(delivery_id, self.deliveries[delivery_id]["arrived"])
        return True

    def site_toggle_link(self) -> bool:
        self.s["site"].link_online = not self.s["site"].link_online
        return True

    def site_depart(self) -> bool:
        delivery_id = self._pick(lambda d: d["phase"] in ("QUARANTINE", "DONE") and not d["departed"])
        if delivery_id is None:
            return False
        self._device(delivery_id, SiteEventType.DEPART)
        self.deliveries[delivery_id]["departed"] = True
        return True

    def site_drain(self) -> bool:
        site, sub = self.s["site"], self.s["sub"]
        pending = site.pending_outbox()
        if not site.link_online or not pending:
            return False
        if self.rng.random() < 0.2:  # the server got some of them, then the gateway died before its answers
            lost_acks = pending[: self.rng.randint(1, len(pending))]
            for envelope in lost_acks:
                sub.ingest_site_envelope(envelope, now_utc=self.now)
            self.m["redeliveries"] += len(lost_acks)
        for envelope, verdict in zip(pending, site.drain_outbox(sub, now_utc=self.now), strict=True):
            self._learn(envelope.event_type, verdict)
        return True

    def _learn(self, event_type: SiteEventType, verdict) -> None:
        d = self.deliveries.get(verdict.delivery_id)
        if d is None:
            return
        if verdict.delivery_state == READY_FOR_SERVER_105:
            d["phase"] = "DONE"
            self.m["deliveries_released"] += 1
        if event_type != SiteEventType.BLIND_COUNT:
            if verdict.outcome == "REJECTED":
                raise AssertionError(f"honest {event_type.value} dead-lettered: {verdict.reject_code}")
            return
        d["awaiting"] = False
        if d["wrong_sku_sent"]:
            d["wrong_sku_sent"] = False
            if (verdict.outcome, verdict.reject_code) != ("REJECTED", "BLIND_CHALLENGE_BINDING"):
                raise AssertionError(f"ATTACK SUCCEEDED: count for another SKU answered {verdict}")
            d["usable"] = True  # a refused count does not spend the challenge
            self.m["attacks_blocked"] += 1
        elif verdict.outcome == "REJECTED":
            assert verdict.reject_code == "BLIND_CHALLENGE_EXPIRED", verdict.reject_code
            self.m["refused:BLIND_CHALLENGE_EXPIRED"] += 1
        elif verdict.delivery_state == DISCREPANCY_HOLD:
            self.m["counts_held"] += 1

    # -- billing ----------------------------------------------------------------------------------------

    def _billable(self, po: str, sku: str) -> int:
        sub = self.s["sub"]
        balances = sub.line_balances(po, sku)
        released = min(balances["105_net"] - balances["122_net"], Decimal(self.po_lines[po][sku][0]))
        return int(released - sub.billed_quantity(po, sku, include_reserved=True))

    def _billable_lines(self) -> list[tuple[str, str, int]]:
        sub = self.s["sub"]
        open_pos = [po for po in sorted(self.po_lines) if self._is_open(po) and not sub.is_po_locked(po)]
        lines = [(po, sku, self._billable(po, sku)) for po in open_pos for sku in sorted(self.po_lines[po])]
        return [line for line in lines if line[2] >= 1]

    def stage_bill(self) -> bool:
        billable = self._billable_lines()
        if not billable:
            return False
        po = self.rng.choice(billable)[0]
        triples: list[tuple[str, str, int]] = []
        for _, sku, available in [line for line in billable if line[0] == po]:
            for part in self._split(self.rng.randint(1, available)):  # one SKU may span several invoice lines
                triples.append((sku, str(part), self.po_lines[po][sku][1]))
        (first_sku, first_qty, first_price), *rest = triples
        proposal = invoice_proposal(
            po, self._id("INV"), first_qty, price=first_price, sku=first_sku, extra_lines=tuple(rest)
        )
        self._route(self.s["sub"].stage_three_way_match(proposal))
        self.m["bills_staged"] += 1
        return True

    # -- accountant, reconciliation and locks -------------------------------------------------------------

    def _faulted_pos(self) -> set[str]:
        return set().union(*(fault["pos"] for fault in self.faults)) if self.faults else set()

    def accountant_fault(self) -> bool:
        """Someone edits the external ledger directly: void, change of amount, move to another PO, loose entry."""
        erp, sub = self.s["erp"], self.s["sub"]
        touched = {fault["doc"] for fault in self.faults}
        posted = [
            doc
            for doc in erp.posted_bill_documents()
            if doc["origin_ref"]
            and doc["external_id"] not in touched
            and sub.bill_status(doc["origin_ref"].removeprefix("NARVI:")) == BILL_POSTED
        ]
        kind = self.rng.choice(("void", "edit", "reassign", "orphan") if posted else ("orphan",))
        if kind == "orphan":
            po = self.rng.choice(sorted(self.po_lines) or ["PO-GHOST"])
            doc_id = erp.manual_accountant_gl_entry(po, self.rng.randint(100, 9_000))
            fault = {"doc": doc_id, "pos": {po}, "undo": lambda: erp.manual_accountant_void(doc_id)}
        else:
            doc = self.rng.choice(posted)
            doc_id, po, amount = doc["external_id"], doc["po_number"], doc["amount_minor"]
            if kind == "void":
                erp.manual_accountant_void(doc_id)
                fault = {"doc": doc_id, "pos": {po}, "undo": lambda: erp.manual_accountant_repost(doc_id)}
            elif kind == "edit":
                erp.manual_accountant_edit_amount(doc_id, amount + self.rng.randint(1, 500))
                fault = {"doc": doc_id, "pos": {po}, "undo": lambda: erp.manual_accountant_edit_amount(doc_id, amount)}
            else:
                other = self.rng.choice([name for name in sorted(self.po_lines) if name != po] or ["PO-GHOST"])
                erp.manual_accountant_reassign_po(doc_id, other)
                fault = {
                    "doc": doc_id,
                    "pos": {po, other},
                    "undo": lambda: erp.manual_accountant_reassign_po(doc_id, po),
                }
        self.faults.append(fault)
        self.m["ledger_faults_injected"] += 1
        return True

    def reconcile(self) -> bool:
        findings = self.s["rec"].reconcile(now_utc=self.now)
        if not findings:
            return False  # a clean run changes nothing
        self.locked |= {finding.po_number for finding in findings}
        self.m["reconciliations_tripped"] += 1
        return True

    def _unlock(self, po: str) -> None:
        proof = sign_unlock(
            approver_keypair=self.s["cfo"], po_number=po, reason_code="DRIFT_CORREGIDO", issued_at_utc=self.now
        )
        self.s["sub"].unlock_po(
            po,
            auth_proof=proof,
            verifier_keys=self.s["approver_keys"],
            charter=self.s["charter"],
            erp=self.s["erp"],
            now_utc=self.now,
        )

    def repair_and_unlock(self) -> bool:
        if not self.faults and not self.locked:
            return False
        still_drifting = sorted(self.locked & self._faulted_pos())
        if still_drifting:  # a signature cannot paper over a difference that is still there
            self._blocked(lambda: self._unlock(still_drifting[0]), {"UNLOCK_DRIFT_NONZERO"}, "unlock with open drift")
        for fault in self.faults:
            fault["undo"]()
        self.faults.clear()
        for po in sorted(self.locked):
            self._unlock(po)
            self.m["signed_unlocks"] += 1
        self.locked.clear()
        return True

    # -- autonomy ------------------------------------------------------------------------------------------

    def _live_drift(self) -> int:
        return sum(abs(finding.delta_minor) for finding in ledger_findings(self.s["sub"], self.s["erp"]))

    def _reading(self, lam_per_shift: float) -> str:
        """The controller reads the shift, the quarantine floor and the ledgers itself."""
        snapshot = self.s["ctrl"].evaluate_pressure(
            lam_per_shift=lam_per_shift,
            p_e_physical=0.05,
            p_e_agent=0.05,
            h_hours_per_exception=0.5,
            n_staff=2.0,
            quarantine=self.s["site"].quarantine_metrics(),
            reconciliation_drift_minor=self._live_drift(),
            now_utc=self.now,
        )
        self.m[f"regime:{snapshot.regime}"] += 1
        return snapshot.regime

    def pressure(self) -> bool:
        was_frozen = self.s["ctrl"].promotion_frozen
        regime = self._reading(400.0 if self.rng.random() < 0.3 else 40.0)
        return regime != "NORMAL" or was_frozen != self.s["ctrl"].promotion_frozen  # a thaw is a transition too

    def rearm(self) -> bool:
        ctrl, charter = self.s["ctrl"], self.s["charter"]
        if ctrl.get_tier(DRAFT) == TIER_T1 and not ctrl.t1_paused:
            return False

        def signed_rearm() -> None:
            proof = sign_promotion(
                executive_keypair=self.s["cfo"],
                charter=charter,
                operations=[DRAFT],
                reason_code="CALMA_VERIFICADA",
                issued_at_utc=self.now,
            )
            ctrl.rearm_and_promote(
                proof=proof,
                charter=charter,
                executive_keys=self.s["exec_keys"],
                b_pressure=0.1,
                gl_drift_minor=self._live_drift(),
                now_utc=self.now,
            )

        if self.faults:
            return self._blocked(signed_rearm, {"REARM_GL_DRIFT_NONZERO"}, "re-arm with open ledger drift")
        self._tick(86_401 if ctrl.rubber_stamp_alerts() else 3_601)  # cooldown, and a day without mechanical approvals
        if ctrl.promotion_frozen:  # a signature and the numbers it claims are never enough on their own
            self._blocked(signed_rearm, {"REARM_PROMOTION_FROZEN"}, "re-arm before the controller read calm")
            self.m["rearms_refused_while_frozen"] += 1
            if self._reading(40.0) != "NORMAL":
                return True  # the floor is still in trouble: the freeze stands
        signed_rearm()
        self._rearmed, self.lazy_reviewer = True, False
        self.m["signed_rearms"] += 1
        for route, target in self.s["queue"].release_held(now_utc=self.now):
            record_id = target if route == "QUEUED" else target.queue_record_id
            staged = self.held.pop(record_id)
            if route == "QUEUED":
                self.pending[record_id] = staged
            else:
                self._execute(target)
        return True

    # -- invariants ---------------------------------------------------------------------------------------

    def check_invariants(self) -> None:
        sub, erp, conn, site, ctrl = self.s["sub"], self.s["erp"], self.s["conn"], self.s["site"], self.s["ctrl"]

        duplicated = erp.connection.execute(
            "SELECT origin_ref FROM erp_documents WHERE origin_ref IS NOT NULL GROUP BY origin_ref HAVING COUNT(*) > 1"
        ).fetchall()
        assert not duplicated, f"more than one ledger document for {duplicated}"
        for ref, external_id, status in conn.execute("SELECT erp_external_ref, external_id, status FROM audit_entries"):
            document = erp.find_by_origin(ref)
            assert document is not None and document["external_id"] == external_id, f"audit entry {ref} has no document"
            assert (document["status"] == "CANCELLED") == (status == "ROLLED_BACK"), (
                f"{ref}: {status} vs {document['status']}"
            )
        for (ref,) in erp.connection.execute("SELECT origin_ref FROM erp_documents WHERE origin_ref IS NOT NULL"):
            known = conn.execute(
                "SELECT 1 FROM audit_entries WHERE erp_external_ref = ? UNION ALL "
                "SELECT 1 FROM pending_items WHERE erp_external_ref = ? AND status = 'APPLYING'",
                (ref, ref),
            ).fetchone()
            assert known is not None, f"ledger document {ref} has neither an audit entry nor a write in flight"

        applied = conn.execute("SELECT idempotency_key, operation FROM audit_entries WHERE status = 'APPLIED'")
        for key, operation in applied.fetchall():
            if operation == "POST_VENDOR_BILL":
                assert sub.bill_status(key) == BILL_POSTED, (
                    f"bill {key} is in the ledger but {sub.bill_status(key)} here"
                )
        reserved = conn.execute(
            "SELECT DISTINCT b.idempotency_key FROM vendor_bills b WHERE b.status = 'PENDING_POST' AND NOT EXISTS ("
            " SELECT 1 FROM pending_items q WHERE q.idempotency_key = b.idempotency_key AND q.status = 'APPLYING')"
        ).fetchall()
        assert not reserved, f"bills reserved with no write in flight: {reserved}"
        twins = conn.execute(
            "SELECT supplier_tax_id, doc_number FROM vendor_bills WHERE status IN ('PENDING_POST', 'POSTED') "
            "GROUP BY supplier_tax_id, doc_number HAVING COUNT(DISTINCT idempotency_key) > 1"
        ).fetchall()
        assert not twins, f"the same invoice number is live twice: {twins}"

        for po, sku, ordered in conn.execute("SELECT po_number, sku, ordered_qty FROM purchase_orders"):
            b = sub.line_balances(po, sku)
            assert min(b.values()) >= 0, f"{po}/{sku}: negative balance {b}"
            assert b["105_net"] + b["124_net"] + b["555_net"] <= b["103_net"] <= Decimal(ordered), (
                f"{po}/{sku}: mass {b}"
            )
            assert b["122_net"] <= b["105_net"], f"{po}/{sku}: returned more than released {b}"
            committed = sub.billed_quantity(po, sku, include_reserved=True)
            assert committed <= b["105_net"] - b["122_net"], f"{po}/{sku}: billed {committed} over released {b}"

        drifting = {finding.po_number for finding in ledger_findings(sub, erp)}
        assert drifting == self._faulted_pos(), f"ledger parity: findings {drifting}, open faults {self._faulted_pos()}"

        unproven = {
            name: rows
            for name, rows in run_control_plane_sql_audit(conn, site.connection, "2026-01-01").items()
            if rows
        }
        assert not unproven, f"SQL audit over the live tables: {unproven}"

        for (ref,) in conn.execute("SELECT erp_external_ref FROM pending_items WHERE status = 'REJECTED'"):
            assert erp.find_by_origin(ref) is None, f"vetoed item {ref} reached the ledger"

        is_t1, paused = ctrl.get_tier(DRAFT) == TIER_T1, ctrl.t1_paused
        assert self._rearmed or not (is_t1 and not self._was_t1), "T1 came back without a signed re-arm"
        assert self._rearmed or not (self._was_paused and not paused), "the T1 hold was lifted without a signed re-arm"
        self._was_t1, self._was_paused = is_t1, paused

        assert site.quarantine_occupancy() <= site.quarantine_capacity + len(site.overflow_events()), (
            "quarantine overrun"
        )
