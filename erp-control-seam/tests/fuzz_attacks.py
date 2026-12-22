"""The attacker's side of the fuzz model: every move here must be refused by a named control.

`AttackerMixin.attack` picks, in random order, the first move whose precondition holds. A move
that the system accepts raises `AssertionError("ATTACK SUCCEEDED: ...")` through `_blocked`.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from erp_control_seam.autonomy import sign_promotion
from erp_control_seam.crypto import (
    DOMAIN_QUEUE_CLEARANCE,
    DOMAIN_SITE_DEVICE,
    KeyPair,
    canonical_hash,
    compute_domain_hmac,
)
from erp_control_seam.governance import queue_clearance_body, sign_human_approval, sign_reject
from erp_control_seam.subledger import SubledgerInvariantError
from erp_control_seam.wire import (
    AuthorizationProof,
    CommandLine,
    LedgerOperation,
    ServerDisposition,
    SiteEventType,
    SiteToServerEnvelope,
)

from stack import CLEARANCE_KEY, DEVICE_KEY, SITE_KEY, SUPPLIER_A, blind_count, command_from_staged, device_event, invoice_proposal

BILL = LedgerOperation.POST_VENDOR_BILL
GATE = SiteEventType.GATE_ARRIVED
OTHER_SKU = {"SKU-1": "SKU-2", "SKU-2": "SKU-1"}


class AttackerMixin:
    """Mixed into `SeamWorld`; uses its stack (`self.s`), clock, random source and bookkeeping."""

    def attack(self) -> bool:
        moves = [
            self._forged_standing_bill,
            self._bill_that_skips_the_queue,
            self._tampered_command,
            self._replayed_command,
            self._raw_device_envelope_to_server,
            self._device_event_out_of_bounds,
            self._spent_permit_again,
            self._release_by_hand_beyond_blocked_stock,
            self._overbilling_in_split_lines,
            self._same_invoice_read_again,
            self._count_for_another_sku,
            self._veto_by_an_outsider,
            self._rollback_of_a_received_po,
            self._rushed_approval,
            self._rearm_by_a_non_executive,
            self._forged_disposition,
            self._split_envelope_t1_bypass,
            self._untrusted_ai_self_approval,
        ]
        self.rng.shuffle(moves)
        return any(move() for move in moves)

    # -- against the writeback gate ---------------------------------------------------------------

    def _some_staged_bill(self):
        bills = [key for key in sorted(self.staged_by_key) if self.staged_by_key[key].operation == BILL]
        return self.staged_by_key[self.rng.choice(bills)] if bills else None

    def _forged_standing_bill(self) -> bool:
        staged = self._some_staged_bill()
        if staged is None:
            return False
        charter = self.s["charter"]
        proof = AuthorizationProof(
            mode="STANDING_CHARTER",
            charter_hash_sha256=charter.charter_hash(),
            principal_id=charter.standing_principal_id,
            nonce=self._id("forged-nonce"),
            issued_at_utc=self.now,
            expires_at_utc=self.now + timedelta(seconds=60),
            signature_ed25519=None,
            reason_code="T1_STANDING_CHARTER_IN_BAND",
        )
        forged = command_from_staged(staged, proof)
        return self._blocked(
            lambda: self.s["wb"].execute(forged, now_utc=self.now),
            {"IRREVERSIBLE_REQUIRES_NAMED_SIGNER"},
            "a bill cleared by nobody, under the standing Charter",
        )

    def _bill_that_skips_the_queue(self) -> bool:
        staged = self._some_staged_bill()
        if staged is None:
            return False
        proof = sign_human_approval(
            approver_keypair=self.s["cfo"],
            staged=staged,
            charter_hash_sha256=self.s["charter"].charter_hash(),
            reason_code="FIRMA_SUELTA",
            issued_at_utc=self.now,
        )
        unsealed = command_from_staged(staged, proof)
        return self._blocked(
            lambda: self.s["wb"].execute(unsealed, now_utc=self.now),
            {"QUEUE_CLEARANCE_INVALID"},
            "a genuinely signed bill that never went through the queue",
        )

    def _tampered_command(self) -> bool:
        known = [*self.applied_bills, *self.cleared]
        if not known:
            return False
        inflated = (CommandLine(sku="SKU-1", uom_code="EA", qty_decimal="9999", unit_price_minor=1000),)
        tampered = self.rng.choice(known).model_copy(update={"lines": inflated})
        return self._blocked(
            lambda: self.s["wb"].execute(tampered, now_utc=self.now),
            {"CONTENT_HASH_MISMATCH"},
            "a cleared command with its lines inflated",
        )

    def _replayed_command(self) -> bool:
        applied = [*self.applied_bills, *self.applied_drafts.values()]
        if self.rolled_back and (not applied or self.rng.random() < 0.3):
            dead = self.rng.choice(self.rolled_back)
            return self._blocked(
                lambda: self.s["wb"].execute(dead, now_utc=self.now),
                {"ROLLED_BACK_KEY_IMMUTABLE"},
                "replay of a rolled-back draft",
            )
        if not applied:
            return False
        command = self.rng.choice(applied)
        outcome = self.s["wb"].execute(command, now_utc=self.now)
        copies = self.s["erp"].count_by_origin(command.erp_external_ref)
        if outcome.applied or not outcome.idempotent_skip or copies != 1:
            raise AssertionError(f"ATTACK SUCCEEDED: replay wrote again ({outcome}, {copies} documents)")
        self.m["attacks_blocked"] += 1
        return True

    def _rollback_of_a_received_po(self) -> bool:
        received = [
            po
            for po in sorted(self.applied_drafts)
            if self.s["conn"].execute("SELECT 1 FROM physical_movements WHERE po_number = ? LIMIT 1", (po,)).fetchone()
        ]
        if not received:
            return False
        key = self.applied_drafts[self.rng.choice(received)].idempotency_key
        return self._blocked(
            lambda: self.s["wb"].rollback_draft(key, reason="BORRAR_HUELLAS", now_utc=self.now),
            {"PO_HAS_RECEIPTS", "PO_HAS_BILLS"},
            "rollback of a PO that already received goods",
        )

    # -- against the queue ----------------------------------------------------------------------------

    def _veto_by_an_outsider(self) -> bool:
        waiting = {**self.pending, **self.held}
        if not waiting:
            return False
        record_id = self.rng.choice(list(waiting))
        proof = sign_reject(
            approver_keypair=KeyPair.generate("intruso@otra.cl"),
            record_id=record_id,
            idempotency_key=waiting[record_id].idempotency_key,
            reason_code="SABOTAJE",
            issued_at_utc=self.now,
        )
        return self._blocked(
            lambda: self.s["queue"].reject(record_id, proof=proof, now_utc=self.now),
            {"UNAUTHORIZED_SIGNER"},
            "veto signed by someone outside the Charter",
        )

    def _rushed_approval(self) -> bool:
        if not self.pending:
            return False
        record_id = self.rng.choice(list(self.pending))
        staged, queue, cfo = self.pending[record_id], self.s["queue"], self.s["cfo"]
        queue.open_for_review(record_id, cfo.principal_id, now_utc=self.now)
        self._tick(2)
        proof = sign_human_approval(
            approver_keypair=cfo,
            staged=staged,
            charter_hash_sha256=self.s["charter"].charter_hash(),
            reason_code="SIN_MIRAR",
            issued_at_utc=self.now,
        )
        try:
            return self._blocked(
                lambda: queue.approve_and_build_command(
                    record_id,
                    auth_proof=proof,
                    confirmed_exposure_minor=staged.computed_exposure_minor,
                    now_utc=self.now,
                ),
                {"MIN_REVIEW_TIME_NOT_MET", "APPROVER_INSUFFICIENT_AUTHORITY"},
                "approval signed two seconds after opening the item",
            )
        finally:
            queue.close_review(record_id, cfo.principal_id)

    def _rearm_by_a_non_executive(self) -> bool:
        charter = self.s["charter"]
        proof = sign_promotion(
            executive_keypair=self.s["buyer"],
            charter=charter,
            operations=[LedgerOperation.CREATE_DRAFT_PO],
            reason_code="ME_AUTORIZO_SOLO",
            issued_at_utc=self.now,
        )
        return self._blocked(
            lambda: self.s["ctrl"].rearm_and_promote(
                proof=proof,
                charter=charter,
                executive_keys=self.s["exec_keys"],
                b_pressure=0.0,
                gl_drift_minor=0,
                now_utc=self.now,
            ),
            {"PROMOTION_REQUIRES_EXECUTIVE"},
            "re-arm signed by someone who is not the Charter's executive",
        )

    # -- against the subledger ----------------------------------------------------------------------------

    def _release_by_hand_beyond_blocked_stock(self) -> bool:
        lines = [(po, sku) for po in sorted(self.po_lines) if self._is_open(po) for sku in sorted(self.po_lines[po])]
        if not lines:
            return False
        po, sku = self.rng.choice(lines)
        b = self.s["sub"].line_balances(po, sku)
        one_too_many = b["103_net"] - b["105_net"] - b["124_net"] - b["555_net"] + 1
        return self._blocked(
            lambda: self.s["sub"].record_movement(
                event_id=self._id("HAND"),
                po_number=po,
                delivery_id="DEL-HAND",
                sku=sku,
                uom_code="EA",
                movement_code="105",
                qty_decimal=one_too_many,
                ts_utc=self.now,
            ),
            {"MASS_CONSERVATION_BREACH", "OVER_RECEIPT_EXCEEDS_PO"},
            "release of more stock than is blocked",
        )

    def _overbilling_in_split_lines(self) -> bool:
        billable = self._billable_lines()
        if not billable:
            return False
        po, sku, available = self.rng.choice(billable)
        price = self.po_lines[po][sku][1]
        twice = invoice_proposal(
            po, self._id("INV-X"), str(available), price=price, sku=sku, extra_lines=((sku, str(available), price),)
        )
        return self._blocked(
            lambda: self.s["sub"].stage_three_way_match(twice),
            {"MASS_OVERBILLING_REJECTED", "OVER_BILLING_EXCEEDS_PO"},
            "one SKU billed twice across two lines of the same invoice",
        )

    # -- against the site seam ------------------------------------------------------------------------------

    def _same_invoice_read_again(self) -> bool:
        """The paper of a posted bill is scanned again and read a little differently: same number, other content."""
        sub = self.s["sub"]
        for command in self.rng.sample(self.applied_bills, k=min(5, len(self.applied_bills))):
            line = command.lines[0]
            qty = "2" if Decimal(line.qty_decimal) == 1 else "1"
            reading = {"price": line.unit_price_minor, "sku": line.sku, "supplier": command.supplier_tax_id}
            try:  # under a new number this reading must pass, so that only the number can stop the old one
                sub.stage_three_way_match(invoice_proposal(command.po_number, self._id("INV"), qty, **reading))
            except SubledgerInvariantError:
                continue
            reread = invoice_proposal(command.po_number, command.doc_number, qty, **reading)
            return self._blocked(
                lambda reread=reread: sub.stage_three_way_match(reread),
                {"DUPLICATE_INVOICE_NUMBER"},
                "the same invoice number read a second time",
            )
        return False

    def _raw_device_envelope_to_server(self) -> bool:
        raw = device_event(self._id("EV-RAW"), "DEL-RAW", "PO-RAW", GATE, self.now)
        return self._blocked(
            lambda: self.s["sub"].ingest_site_envelope(raw, now_utc=self.now),
            {"UNSIGNED_RAW_DEVICE_ENVELOPE"},
            "a device envelope sent straight to the server",
        )

    def _device_event_out_of_bounds(self) -> bool:
        fresh = device_event(self._id("EV-X"), "DEL-X", "PO-X", GATE, self.now)
        offline = fresh.model_copy(update={"offline_buffered": True})
        claims_offline = offline.model_copy(
            update={"site_hmac_sha256": compute_domain_hmac(DEVICE_KEY, DOMAIN_SITE_DEVICE, offline.signing_body())}
        )
        as_gateway = SiteToServerEnvelope.seal_as_gateway(
            site_gateway_key=SITE_KEY, source=fresh, offline_buffered=False, seq_no=1, prev_event_hash="GENESIS"
        )
        envelope, expected = self.rng.choice(
            [
                (
                    device_event(self._id("EV-X"), "DEL-X", "PO-X", GATE, self.now, site_id="OTRO-SITIO"),
                    "SITE_ID_MISMATCH",
                ),
                (
                    device_event(self._id("EV-X"), "DEL-X", "PO-X", GATE, self.now - timedelta(days=1)),
                    "STALE_EVENT_REJECTED",
                ),
                (claims_offline, "FORGED_GATEWAY_METADATA"),
                (as_gateway, "HMAC_VERIFICATION_FAILED"),
            ]
        )
        return self._blocked(
            lambda: self.s["site"].ingest_event(envelope, now_utc=self.now), {expected}, f"device event: {expected}"
        )

    def _spent_permit_again(self) -> bool:
        waiting = self._pick(lambda d: d["phase"] == "WAITING")
        if waiting is None or self.spent_permit is None:
            return False
        return self._blocked(
            lambda: self._device(waiting, SiteEventType.BLOCKED_103, permit=self.spent_permit),
            {"BREAK_GLASS_REPLAY", "BREAK_GLASS_NOT_REQUIRED"},
            "a break-glass permit presented a second time",
        )

    def _count_for_another_sku(self) -> bool:
        """The node is blind and chains it; the server must dead-letter it (checked when the outbox drains)."""
        delivery_id = self._pick(lambda d: d["phase"] == "QUARANTINE" and d["usable"] and not d["awaiting"])
        if delivery_id is None:
            return False
        d = self.deliveries[delivery_id]
        self._device(delivery_id, SiteEventType.BLIND_COUNT, blind_count(d["challenge"], [(OTHER_SKU[d["sku"]], "1")]))
        d["usable"], d["awaiting"], d["wrong_sku_sent"] = False, True, True
        return True

    def _forged_disposition(self) -> bool:
        pending = self.s["site"].pending_outbox()
        if not pending:
            return False
        envelope = pending[0]
        forged = ServerDisposition.mint(
            site_gateway_key=DEVICE_KEY,  # anything but the gateway key the server signs with
            site_id=envelope.site_id,
            seq_no=envelope.seq_no,
            event_id=envelope.event_id,
            delivery_id=envelope.delivery_id,
            envelope_hash=canonical_hash(envelope.signing_body()),
            outcome="APPLIED",
            reject_code=None,
            delivery_state="READY_FOR_SERVER_105",
        )
        return self._blocked(
            lambda: self.s["site"].apply_server_disposition(forged),
            {"DISPOSITION_HMAC_INVALID"},
            "a release verdict not signed by the server",
        )

    # -- against [1A] split envelope and [1B] UNTRUSTED_AI SoD ------------------------------------------

    def _split_envelope_t1_bypass(self) -> bool:
        charter = self.s["charter"]
        env = charter.envelope_for(LedgerOperation.CREATE_DRAFT_PO)
        row = self.s["conn"].execute(
            "SELECT COALESCE(SUM(computed_exposure_minor), 0) FROM audit_entries "
            "WHERE auth_mode = 'STANDING_CHARTER' AND operation = 'CREATE_DRAFT_PO' "
            "  AND supplier_tax_id = ? AND currency = 'USD' AND created_at_epoch > ?",
            (SUPPLIER_A, self.now.timestamp() - 86400.0),
        ).fetchone()
        used = int(row[0])
        if env is None or used <= 0:
            return False
        remaining = env.max_exposure_minor - used
        if remaining >= 1000:
            qty = (remaining // 1000) + 1
            if qty * 1000 > env.max_exposure_minor:
                return False
        else:
            qty = 2
        if qty * 1000 > charter.max_loss_minor:
            return False
        po = self._id("PO-ATK-SPLIT")
        staged = self.s["sub"].stage_draft_po_command(
            po_number=po, supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", str(qty), 1000)]
        )
        standing = AuthorizationProof(
            mode="STANDING_CHARTER",
            charter_hash_sha256=charter.charter_hash(),
            principal_id=charter.standing_principal_id,
            nonce=self._id("forged-t1-nonce"),
            issued_at_utc=self.now,
            expires_at_utc=self.now + timedelta(seconds=60),
            signature_ed25519=None,
            reason_code="T1_STANDING_CHARTER_IN_BAND",
        )
        unsealed = command_from_staged(staged, standing).model_copy(update={"queue_record_id": self._id("pend-atk")})
        seal = compute_domain_hmac(CLEARANCE_KEY, DOMAIN_QUEUE_CLEARANCE, queue_clearance_body(unsealed))
        forged = unsealed.model_copy(update={"queue_clearance_mac": seal})
        return self._blocked(
            lambda: self.s["wb"].execute(forged, now_utc=self.now),
            {"T1_ENVELOPE_CUMULATIVE_CAP_EXCEEDED", "T1_CUMULATIVE_CAP_EXCEEDED"},
            "split T1 command exceeding rolling envelope limit",
        )

    def _untrusted_ai_self_approval(self) -> bool:
        from erp_control_seam.wire import Taint

        buyer = self.s["buyer"]
        po = self._id("PO-ATK-AI")
        staged = self.s["sub"].stage_draft_po_command(
            po_number=po,
            supplier_tax_id=SUPPLIER_A,
            lines=[("SKU-1", "EA", "2", 1000)],
            source_taint=Taint.UNTRUSTED_AI,
            initiator_id=buyer.principal_id,
        )
        route, rec_id, _ = self.s["queue"].submit(staged, now_utc=self.now)
        if route != "QUEUED":
            raise AssertionError(f"ATTACK SUCCEEDED: UNTRUSTED_AI did not queue ({route})")
        self.s["queue"].open_for_review(rec_id, buyer.principal_id, now_utc=self.now)
        self._tick(6)
        proof = sign_human_approval(
            approver_keypair=buyer,
            staged=staged,
            charter_hash_sha256=self.s["charter"].charter_hash(),
            reason_code="SELF_BYPASS",
            issued_at_utc=self.now,
        )
        try:
            return self._blocked(
                lambda: self.s["queue"].approve_and_build_command(
                    rec_id,
                    auth_proof=proof,
                    confirmed_exposure_minor=staged.computed_exposure_minor,
                    now_utc=self.now,
                ),
                {"SOD_SELF_APPROVAL_FORBIDDEN"},
                "UNTRUSTED_AI self-approval without owner override",
            )
        finally:
            self.s["queue"].close_review(rec_id, buyer.principal_id)
