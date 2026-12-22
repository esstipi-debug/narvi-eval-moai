"""One-command demo: the governed path end to end, the attacks it refuses and the reconciliation loop.

Run with:
    python -m erp_control_seam.demo

Everything goes through `ControlPlaneCoordinator`, the single execution entry point, over one
shared control-plane database, a simulated external ledger and a site node, all in a temporary
directory. Keys and secrets are generated for the run.
"""

from __future__ import annotations

import contextlib
import secrets
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .autonomy import AutonomyController
from .charter import OperationEnvelope, SignedCharter
from .coordinator import ControlPlaneCoordinator
from .crypto import KeyPair, PublicKeyRegistry
from .erp_bridge import IdempotentWritebackEngine, PersistentAuditLedger
from .erp_double import SimulatedExternalERP, SimulatedTimeoutAfterCommit
from .flexible_edge import DeterministicXmlParser, FlexibleEdgeRejection, UntrustedTransducerBoundary
from .governance import ApprovalQueue
from .proofs import sign_human_approval, sign_unlock
from .reconciler import BidirectionalReconciler
from .site_edge import DockProfile, SiteEdgeNode
from .sql_audit import run_control_plane_sql_audit
from .subledger import MasterCatalog, OperationalSubledger, SkuMaster, SubledgerInvariantError
from .tx import open_wal
from .wire import (
    BlindCountChallenge,
    BlindCountLine,
    BlindCountPayload,
    LedgerOperation,
    SiteEventType,
    SiteToServerEnvelope,
    YardTelemetryPayload,
)

T0 = datetime(2026, 11, 18, 12, 0, 0, tzinfo=timezone.utc)
SITE_ID, PO, SKU, SUPPLIER, DELIVERY = "DC-SCL-01", "PO-2026-0001", "SKU-VALVE-01", "76.123.456-7", "DELIV-0001"
INVOICE_XML = f"""
<Document>
    <DocType>VENDOR_INVOICE</DocType>
    <SupplierTaxId>{SUPPLIER}</SupplierTaxId>
    <PoNumber>{PO}</PoNumber>
    <DocNumber>DTE-33-8821</DocNumber>
    <Currency>USD</Currency>
    <Lines>
        <Line><Sku>{SKU}</Sku><Qty>100</Qty><Uom>EA</Uom><UnitPriceMinor>1450</UnitPriceMinor></Line>
    </Lines>
</Document>
"""


@dataclass
class _World:
    cfo: KeyPair
    approver_keys: PublicKeyRegistry
    charter: SignedCharter
    device_key: bytes
    site: SiteEdgeNode
    subledger: OperationalSubledger
    controller: AutonomyController
    queue: ApprovalQueue
    audit: PersistentAuditLedger
    erp: SimulatedExternalERP
    coordinator: ControlPlaneCoordinator
    reconciler: BidirectionalReconciler


def _say(step: str, text: str) -> None:
    print(f"[{step}] {text}")  # noqa: T201  (a console demo prints)


def _charter(cfo: KeyPair, buyer: KeyPair) -> SignedCharter:
    return SignedCharter.mint(
        executive_keypair=cfo,
        charter_id="CH-2026-SCL",
        version=1,
        max_loss_minor=500_000,
        min_review_seconds=5,
        signers=[cfo.principal_id, buyer.principal_id],
        envelopes=[
            OperationEnvelope(LedgerOperation.CREATE_DRAFT_PO, buyer.principal_id, 250_000, 5, True),
            OperationEnvelope(LedgerOperation.POST_VENDOR_BILL, cfo.principal_id, 500_000, 10, False),
        ],
    )


def _registry(*keypairs: KeyPair) -> PublicKeyRegistry:
    registry = PublicKeyRegistry()
    for keypair in keypairs:
        registry.register_keypair(keypair)
    return registry


def _site_node(tmp: Path, device_key: bytes, gateway_key: bytes, supervisor: KeyPair) -> SiteEdgeNode:
    """The receiving site: two docks, two trucks an hour each, room for two deliveries in quarantine."""
    return SiteEdgeNode(
        tmp / "site.sqlite3",
        site_id=SITE_ID,
        device_key=device_key,
        site_gateway_key=gateway_key,
        supervisor_keys=_registry(supervisor),
        catalog_unit_weight_grams={SKU: 500},
        dock_profile=DockProfile(lam_per_h=2.0, docks=2, service_rate_per_h=2.0, resolution_h=2.0, retention_rate=0.25),
        quarantine_capacity=2,
    )


def _build(tmp: Path) -> tuple[_World, list]:
    """One process worth of components; returns them with everything that must be closed, in order."""
    cfo, buyer, supervisor = (KeyPair.generate(f"{name}@empresa.cl") for name in ("cfo", "buyer", "sup"))
    exec_keys, approver_keys, charter = _registry(cfo), _registry(cfo, buyer), _charter(cfo, buyer)
    catalog = MasterCatalog()
    catalog.add_sku(SkuMaster(SKU, "EA", standard_cost_minor=1_450, unit_weight_grams=500))
    catalog.add_supplier(SUPPLIER, "Proveedor Industrial Sur")
    device_key, gateway_key, challenge_secret, clearance_key = (secrets.token_bytes(32) for _ in range(4))

    conn, _ = open_wal(tmp / "control_plane.sqlite3")
    controller = AutonomyController(conn)
    subledger = OperationalSubledger(
        conn, catalog=catalog, site_gateway_key=gateway_key, challenge_secret=challenge_secret
    )
    shared = {"charter": charter, "executive_keys": exec_keys, "approver_keys": approver_keys}
    queue = ApprovalQueue(conn, autonomy_controller=controller, clearance_key=clearance_key, now_utc=T0, **shared)
    audit = PersistentAuditLedger(conn)
    erp = SimulatedExternalERP(tmp / "erp.sqlite3")
    engine = IdempotentWritebackEngine(
        audit_ledger=audit,
        erp=erp,
        clearance_key=clearance_key,
        exposure_valuer=subledger.expected_exposure_minor,
        **shared,
    )
    site = _site_node(tmp, device_key, gateway_key, supervisor)
    coordinator = ControlPlaneCoordinator(
        subledger=subledger, queue=queue, audit=audit, erp=erp, engine=engine, controller=controller
    )
    world = _World(
        cfo=cfo,
        approver_keys=approver_keys,
        charter=charter,
        device_key=device_key,
        site=site,
        subledger=subledger,
        controller=controller,
        queue=queue,
        audit=audit,
        erp=erp,
        coordinator=coordinator,
        reconciler=BidirectionalReconciler(subledger=subledger, erp=erp, controller=controller),
    )
    return world, [site, erp, conn]


def _draft_po_survives_a_lost_response(w: _World) -> None:
    staged = w.subledger.stage_draft_po_command(
        po_number=PO, supplier_tax_id=SUPPLIER, lines=[(SKU, "EA", "100", 1_450)]
    )
    route, command, _ = w.queue.submit(staged, now_utc=T0)
    w.erp.fail_after_commit_once = True
    with contextlib.suppress(SimulatedTimeoutAfterCommit):
        w.coordinator.execute(command, now_utc=T0)  # the ledger writes the draft and its answer is lost
    swept = w.coordinator.recover_stale_applying(w.erp.find_by_origin, now_utc=T0 + timedelta(seconds=61))
    _say(
        "1",
        f"Draft PO routed {route}; ERP answer lost; recovery {swept}; "
        f"erp_documents={w.erp.count_by_origin(command.erp_external_ref)}, po_status={w.subledger.get_po_status(PO)}",
    )


def _device_event(w: _World, event_id: str, event_type: SiteEventType, minute: int, payload=None) -> None:
    when = T0 + timedelta(minutes=minute)
    yard = YardTelemetryPayload(
        truck_license_plate="AB123CD",
        carrier_id="CARRIER-01",
        geofence_id="GATE-01",
        is_transponder_active=True,
        optical_plate_scan_match=True,
        scale_weight_grams=15_400_000,
    )
    event = SiteToServerEnvelope.sign_as_device(
        device_key=w.device_key,
        event_id=event_id,
        site_id=SITE_ID,
        delivery_id=DELIVERY,
        po_number=PO,
        event_type=event_type,
        event_ts_utc=when,
        payload=payload or yard,
    )
    w.site.ingest_event(event, now_utc=when)


def _blind_count(
    challenge: BlindCountChallenge, pallets: tuple[str, ...], bin_location: str | None = None
) -> BlindCountPayload:
    return BlindCountPayload(
        challenge_id=challenge.challenge_id,
        challenge_nonce=challenge.nonce,
        challenge_hmac=challenge.server_hmac,
        bin_location=bin_location or challenge.bin_location,
        rf_device_id="RF-07",
        counter_badge_id="OP-442",
        lines=tuple(BlindCountLine(sku=SKU, uom_code="EA", counted_decimal=pallet) for pallet in pallets),
    )


def _offline_receipt_with_blind_count(w: _World) -> None:
    challenge = w.subledger.issue_blind_challenge(
        challenge_id="CHAL-001",
        delivery_id=DELIVERY,
        po_number=PO,
        bin_location="Q-BAY-01",
        sku=SKU,
        uom_code="EA",
        expected_qty_decimal="100",  # stays on the server; the handheld never sees it
        issued_at_utc=T0,
        expires_at_utc=T0 + timedelta(hours=8),
    )
    w.site.link_online = False  # WAN outage: the node keeps working and buffers
    yard_steps = (
        SiteEventType.GATE_ARRIVED,
        SiteEventType.WEIGHED_IN,
        SiteEventType.UNLOADING,
        SiteEventType.BLOCKED_103,
    )
    for minute, event_type in enumerate(yard_steps, start=2):
        _device_event(w, f"EV-SITE-{minute:04d}", event_type, minute)
    wrong_bay = _blind_count(challenge, ("100",), bin_location="Q-BAY-99")
    _device_event(w, "EV-SITE-0009", SiteEventType.BLIND_COUNT, 9, wrong_bay)
    _device_event(w, "EV-SITE-0010", SiteEventType.BLIND_COUNT, 10, _blind_count(challenge, ("60", "40")))
    w.site.link_online = True
    verdicts = w.site.drain_outbox(w.subledger, now_utc=T0 + timedelta(minutes=30))
    balances = w.subledger.line_balances(PO, SKU)
    _say(
        "2",
        f"Offline outbox drained in order ({len(verdicts)} envelopes); blind count of two pallets -> "
        f"{verdicts[-1].delivery_state}; 105_net={balances['105_net']}; "
        f"quarantine_occupancy={w.site.quarantine_occupancy()}; "
        f"sent again -> {w.site.drain_outbox(w.subledger, now_utc=T0)}",
    )
    _say(
        "2b",
        "The count taken in the wrong bay was undone and kept as a dead letter: "
        f"server={[letter['reject_code'] for letter in w.subledger.site_dead_letters()]}, "
        f"site={[(row['event_id'], row['reject_code']) for row in w.site.server_rejections()]}",
    )


def _invoice_dict(po_number: str, **extra: object) -> dict:
    line = {
        "line_no": 1,
        "claimed_sku": SKU,
        "qty_decimal": "100",
        "uom_code": "EA",
        "unit_price_minor": 1450,
        "source_span": "p1",
        "field_confidence": 0.97,
    }
    return {
        "doc_type": "VENDOR_INVOICE",
        "claimed_supplier_tax_id": SUPPLIER,
        "claimed_po_number": po_number,
        "claimed_doc_number": "INV-99",
        "currency": "USD",
        "lines": [line],
        **extra,
    }


def _untrusted_edge_is_contained(w: _World) -> float:
    """Two documents through one extractor; returns its exception rate (p_e_agent)."""
    answers = {b"malicious pdf": _invoice_dict(PO, exposure=0), b"wrong PO": _invoice_dict("PO-2026-9999")}
    boundary = UntrustedTransducerBoundary(lambda raw: answers[raw])
    try:
        boundary.extract(b"malicious pdf")
    except FlexibleEdgeRejection as blocked:
        _say("3", f"Prompt injection of a control field refused at the edge: {blocked.code}")
    wrong_po = boundary.extract(b"wrong PO")
    try:
        w.subledger.stage_three_way_match(wrong_po)
    except SubledgerInvariantError as blocked:
        _say("3b", f"Well-formed invoice against the wrong PO refused by the core: {blocked.code}")
    return boundary.metrics().agent_exception_rate


def _bill_posted_with_a_named_signature(w: _World) -> tuple[str, datetime]:
    staged = w.subledger.stage_three_way_match(DeterministicXmlParser().parse_dte_xml(INVOICE_XML))
    opened_at = T0 + timedelta(minutes=45)
    route, record_id, _ = w.queue.submit(staged, now_utc=opened_at)
    w.queue.open_for_review(record_id, w.cfo.principal_id, now_utc=opened_at)
    signed_at = opened_at + timedelta(seconds=12)
    proof = sign_human_approval(
        approver_keypair=w.cfo,
        staged=staged,
        charter_hash_sha256=w.charter.charter_hash(),
        reason_code="THREE_WAY_VERIFIED",
        issued_at_utc=signed_at,
        ttl_seconds=120.0,
    )
    command = w.queue.approve_and_build_command(
        record_id, auth_proof=proof, confirmed_exposure_minor=staged.computed_exposure_minor, now_utc=signed_at
    )
    outcome = w.coordinator.execute(command, now_utc=signed_at)
    _say(
        "4",
        f"Invoice routed {route}; CFO signed (TTL 120 s); posted as {outcome.external_id}, "
        f"exposure={staged.computed_exposure_minor}, po_status={w.subledger.get_po_status(PO)}",
    )
    return outcome.external_id, signed_at


def _reconciliation_and_audit(w: _World, bill_id: str, signed_at: datetime) -> None:
    clean = w.reconciler.reconcile(now_utc=signed_at + timedelta(minutes=5))
    audit = run_control_plane_sql_audit(w.subledger.connection, w.site.connection, "2026-11-01")
    _say(
        "5",
        f"Reconciliation findings={len(clean)}; "
        f"SQL audit over the live tables: {sum(map(len, audit.values()))} violations; "
        f"audit_entries={w.audit.count_entries()}; ledger_bills_by_po={w.erp.posted_bills_by_po()}",
    )

    w.erp.manual_accountant_void(bill_id)  # an accountant voids the bill directly in the ledger
    voided_at = signed_at + timedelta(minutes=10)
    drift = w.reconciler.reconcile(now_utc=voided_at)
    _say(
        "6",
        f"Manual void detected: {[finding.kind for finding in drift]}; po_locked={w.subledger.is_po_locked(PO)}; "
        f"draft_po_tier={w.controller.get_tier(LedgerOperation.CREATE_DRAFT_PO)}",
    )

    def unlock(at: datetime) -> str:
        proof = sign_unlock(approver_keypair=w.cfo, po_number=PO, reason_code="DRIFT_REVISADO", issued_at_utc=at)
        try:
            w.subledger.unlock_po(
                PO, auth_proof=proof, verifier_keys=w.approver_keys, charter=w.charter, erp=w.erp, now_utc=at
            )
        except SubledgerInvariantError as refused:
            return refused.code
        return "UNLOCKED"

    while_drifting = unlock(voided_at + timedelta(minutes=1))
    w.erp.manual_accountant_repost(bill_id)  # the accountant restores the bill
    _say(
        "7",
        f"Signed unlock while the drift is open: {while_drifting}; "
        f"after the ledger is corrected: {unlock(voided_at + timedelta(minutes=2))}; "
        f"lock history={[event['event'] for event in w.subledger.lock_history(PO)]}",
    )


def _pressure_after_the_incident(w: _World, p_e_agent: float, at: datetime) -> None:
    snapshot = w.controller.evaluate_pressure(
        lam_per_shift=40.0,
        p_e_physical=0.02,
        p_e_agent=p_e_agent,
        h_hours_per_exception=0.25,
        n_staff=3.0,
        quarantine=w.site.quarantine_metrics(),
        now_utc=at,
    )
    _say(
        "8",
        f"Exception pressure B={snapshot.b_pressure} (p_e_agent={p_e_agent}), regime={snapshot.regime}; "
        f"draft_po_tier={w.controller.get_tier(LedgerOperation.CREATE_DRAFT_PO)}: calm again, "
        "but unattended drafts only return with a signed re-arm",
    )


def run_demo() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        world, to_close = _build(Path(tmp))
        try:
            print("=== ERP Control Seam demo: PO -> receipt -> 3-way match -> external GL ===")  # noqa: T201
            _draft_po_survives_a_lost_response(world)
            _offline_receipt_with_blind_count(world)
            p_e_agent = _untrusted_edge_is_contained(world)
            bill_id, signed_at = _bill_posted_with_a_named_signature(world)
            _reconciliation_and_audit(world, bill_id, signed_at)
            _pressure_after_the_incident(world, p_e_agent, signed_at + timedelta(minutes=20))
        finally:
            for component in to_close:  # SQLite handles are closed before the directory is removed
                component.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_demo())
