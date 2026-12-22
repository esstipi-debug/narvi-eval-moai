"""Shared test stack: control plane, simulated ERP and site node over a temporary directory.

Every suite builds its world through `make_stack` and tears it down with `close_stack`, so
SQLite connections are always closed before pytest removes `tmp_path` (Windows keeps open files locked).
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from erp_control_seam.autonomy import AutonomyController
from erp_control_seam.charter import OperationEnvelope, PolicyVerdict, SignedCharter
from erp_control_seam.coordinator import ControlPlaneCoordinator
from erp_control_seam.crypto import KeyPair, PublicKeyRegistry
from erp_control_seam.erp_bridge import IdempotentWritebackEngine, PersistentAuditLedger, WritebackOutcome
from erp_control_seam.erp_double import SimulatedExternalERP
from erp_control_seam.reconciler import BidirectionalReconciler
from erp_control_seam.flexible_edge import UntrustedTransducerBoundary
from erp_control_seam.governance import ApprovalQueue, sign_human_approval
from erp_control_seam.site_edge import DockProfile, SiteEdgeNode
from erp_control_seam.subledger import MasterCatalog, OperationalSubledger, SkuMaster, StagedOperationProposal
from erp_control_seam.tx import open_wal
from erp_control_seam.wire import (
    AuthorizationProof,
    BlindCountChallenge,
    BlindCountLine,
    BlindCountPayload,
    BreakGlassPayload,
    InboundDocumentProposal,
    LedgerOperation,
    SignedLedgerCommand,
    SiteEventPayload,
    SiteEventType,
    SiteToServerEnvelope,
    YardTelemetryPayload,
)

T0 = datetime(2026, 11, 18, 14, 0, 0, tzinfo=timezone.utc)
DEVICE_KEY = b"site-device-secret-0123456789abc"
SITE_KEY = b"site-gateway-secret-0123456789ab"
CHAL_KEY = b"blind-challenge-secret-987654321"
CLEARANCE_KEY = b"queue-clearance-secret-012345678"
SUPPLIER_A = "76.111.111-1"
SUPPLIER_B = "76.222.222-2"

SITE_WEIGHTS_G = {"SKU-1": 500, "SKU-2": 750}
# Two docks serving two trucks an hour each, two arrivals an hour, a quarter of them retained two hours.
DOCK = DockProfile(lam_per_h=2.0, docks=2, service_rate_per_h=2.0, resolution_h=2.0, retention_rate=0.25)

Stack = dict[str, Any]


def registry(*keypairs: KeyPair) -> PublicKeyRegistry:
    registry = PublicKeyRegistry()
    for keypair in keypairs:
        registry.register_keypair(keypair)
    return registry


def make_charter(
    cfo: KeyPair,
    buyer: KeyPair,
    *,
    charter_id: str = "CH-AR",
    version: int = 1,
    max_loss_minor: int = 500_000,
    draft_envelope_max: int = 500_000,
    bill_envelope_max: int = 500_000,
    max_supplier_sku_exposure_minor: int | None = None,
    max_supplier_sku_qty_decimal: str | None = None,
    supplier_sku_window_seconds: int | None = None,
    supplier_sku_cooldown_seconds: int | None = None,
) -> SignedCharter:
    return SignedCharter.mint(
        executive_keypair=cfo,
        charter_id=charter_id,
        version=version,
        max_loss_minor=max_loss_minor,
        min_review_seconds=5,
        signers=[cfo.principal_id, buyer.principal_id],
        envelopes=[
            OperationEnvelope(
                LedgerOperation.CREATE_DRAFT_PO,
                buyer.principal_id,
                draft_envelope_max,
                5,
                True,
                max_supplier_sku_exposure_minor=max_supplier_sku_exposure_minor,
                max_supplier_sku_qty_decimal=max_supplier_sku_qty_decimal,
                supplier_sku_window_seconds=supplier_sku_window_seconds,
                supplier_sku_cooldown_seconds=supplier_sku_cooldown_seconds,
            ),
            OperationEnvelope(LedgerOperation.POST_VENDOR_BILL, cfo.principal_id, bill_envelope_max, 5, False),
        ],
    )


def make_catalog() -> MasterCatalog:
    catalog = MasterCatalog()
    catalog.add_sku(SkuMaster("SKU-1", "EA", 1_000, 500))
    catalog.add_sku(SkuMaster("SKU-2", "EA", 2_000, 750))
    catalog.add_supplier(SUPPLIER_A, "Proveedor Alpha")
    catalog.add_supplier(SUPPLIER_B, "Proveedor Beta")
    return catalog


def make_stack(
    tmp_path: Path | None,
    *,
    max_loss_minor: int = 500_000,
    draft_envelope_max: int = 500_000,
    bill_envelope_max: int = 500_000,
    max_supplier_sku_exposure_minor: int | None = None,
    max_supplier_sku_qty_decimal: str | None = None,
    supplier_sku_window_seconds: int | None = None,
    supplier_sku_cooldown_seconds: int | None = None,
    quarantine_capacity: int = 5,
    reuse: Stack | None = None,
    erp_factory: Callable[[Path | str], Any] = SimulatedExternalERP,
) -> Stack:
    """One process worth of components: a shared control-plane database, the ERP double and a site node.

    `reuse` rebuilds every component over the same files with the same people and Charter: a restart.
    With `tmp_path=None` the three databases live in memory (one process, no restart).
    `erp_factory` builds the external ledger from its database path; by default, the ERP double.
    """

    def database(name: str) -> Path | str:
        return ":memory:" if tmp_path is None else tmp_path / name

    cfo = reuse["cfo"] if reuse else KeyPair.generate("cfo@empresa.cl")
    buyer = reuse["buyer"] if reuse else KeyPair.generate("buyer@empresa.cl")
    sup = reuse["sup"] if reuse else KeyPair.generate("sup@empresa.cl")
    exec_keys = registry(cfo)
    approver_keys = registry(cfo, buyer)
    sup_keys = registry(sup)
    charter = (
        reuse["charter"]
        if reuse
        else make_charter(
            cfo,
            buyer,
            max_loss_minor=max_loss_minor,
            draft_envelope_max=draft_envelope_max,
            bill_envelope_max=bill_envelope_max,
            max_supplier_sku_exposure_minor=max_supplier_sku_exposure_minor,
            max_supplier_sku_qty_decimal=max_supplier_sku_qty_decimal,
            supplier_sku_window_seconds=supplier_sku_window_seconds,
            supplier_sku_cooldown_seconds=supplier_sku_cooldown_seconds,
        )
    )
    conn, _ = open_wal(database("control_plane.sqlite3"))
    ctrl = AutonomyController(conn)
    sub = OperationalSubledger(conn, catalog=make_catalog(), site_gateway_key=SITE_KEY, challenge_secret=CHAL_KEY)
    queue = ApprovalQueue(
        conn,
        charter=charter,
        executive_keys=exec_keys,
        approver_keys=approver_keys,
        autonomy_controller=ctrl,
        clearance_key=CLEARANCE_KEY,
        now_utc=T0,
    )
    audit = PersistentAuditLedger(conn)
    erp = erp_factory(database("erp.sqlite3"))
    engine = IdempotentWritebackEngine(
        audit_ledger=audit,
        erp=erp,
        charter=charter,
        executive_keys=exec_keys,
        approver_keys=approver_keys,
        clearance_key=CLEARANCE_KEY,
        exposure_valuer=sub.expected_exposure_minor,
    )
    coordinator = ControlPlaneCoordinator(
        subledger=sub, queue=queue, audit=audit, erp=erp, engine=engine, controller=ctrl
    )
    site = make_site(database("site.sqlite3"), supervisor_keys=sup_keys, quarantine_capacity=quarantine_capacity)
    return {
        "dir": tmp_path,
        "conn": conn,
        "cfo": cfo,
        "buyer": buyer,
        "sup": sup,
        "charter": charter,
        "exec_keys": exec_keys,
        "approver_keys": approver_keys,
        "sup_keys": sup_keys,
        "site": site,
        "sub": sub,
        "ctrl": ctrl,
        "queue": queue,
        "audit": audit,
        "erp": erp,
        "engine": engine,
        "wb": coordinator,
        "rec": BidirectionalReconciler(subledger=sub, erp=erp, controller=ctrl),
    }


def make_site(
    db: Path | str,
    *,
    supervisor_keys: PublicKeyRegistry,
    site_id: str = "DC-01",
    quarantine_capacity: int = 5,
    dock_profile: DockProfile = DOCK,
) -> SiteEdgeNode:
    return SiteEdgeNode(
        db,
        site_id=site_id,
        device_key=DEVICE_KEY,
        site_gateway_key=SITE_KEY,
        supervisor_keys=supervisor_keys,
        catalog_unit_weight_grams=SITE_WEIGHTS_G,
        dock_profile=dock_profile,
        quarantine_capacity=quarantine_capacity,
    )


def close_stack(s: Stack) -> None:
    """Close every SQLite handle; safe to call twice."""
    for key in ("site", "sub", "queue", "audit", "erp", "ctrl", "conn"):
        component = s.get(key)
        if component is not None:
            with contextlib.suppress(Exception):  # teardown must never mask the test outcome
                component.close()


def invoice_proposal(
    po: str,
    doc: str,
    qty: str,
    *,
    price: int = 1000,
    sku: str = "SKU-1",
    supplier: str = SUPPLIER_A,
    extra_lines: tuple[tuple[str, str, int], ...] = (),
) -> InboundDocumentProposal:
    """Vendor invoice entering through the untrusted edge; `extra_lines` are (sku, qty, price) triples."""
    triples = ((sku, qty, price), *extra_lines)
    lines = [
        {
            "line_no": index,
            "claimed_sku": line_sku,
            "qty_decimal": line_qty,
            "uom_code": "EA",
            "unit_price_minor": line_price,
            "source_span": f"p{index}",
            "field_confidence": 0.99,
        }
        for index, (line_sku, line_qty, line_price) in enumerate(triples, start=1)
    ]
    extracted = {
        "doc_type": "VENDOR_INVOICE",
        "claimed_supplier_tax_id": supplier,
        "claimed_po_number": po,
        "claimed_doc_number": doc,
        "currency": "USD",
        "lines": lines,
    }
    return UntrustedTransducerBoundary(lambda _raw: extracted).extract(doc.encode())


def command_from_staged(staged: StagedOperationProposal, proof: AuthorizationProof) -> SignedLedgerCommand:
    """What a caller can assemble without the queue: everything except its clearance seal."""
    return SignedLedgerCommand(
        idempotency_key=staged.idempotency_key,
        erp_external_ref=staged.erp_external_ref,
        operation=staged.operation,
        po_number=staged.po_number,
        supplier_tax_id=staged.supplier_tax_id,
        doc_number=staged.doc_number,
        currency=staged.currency,
        lines=staged.lines,
        risk_tier=staged.risk_tier,
        source_taint=staged.source_taint,
        initiator_id=staged.initiator_id,
        computed_exposure_minor=staged.computed_exposure_minor,
        content_hash_sha256=staged.content_hash_sha256,
        source_document_sha256=staged.source_document_sha256,
        authorization=proof,
    )


def receive(s: Stack, po: str, qty: int, *, sku: str = "SKU-1", price: int = 1000, supplier: str = SUPPLIER_A) -> None:
    """Register the PO line, open the PO as if its draft were already in the ERP, and receive it in full."""
    sub: OperationalSubledger = s["sub"]
    sub.register_po_line(
        po_number=po, supplier_tax_id=supplier, sku=sku, uom_code="EA", ordered_qty=str(qty), unit_price_minor=price
    )
    sub.mark_po_open(po, erp_external_id=f"ERP-PO-{po}")
    for code in ("103", "105"):
        sub.record_movement(
            event_id=f"{po}-{sku}-{code}",
            po_number=po,
            delivery_id=f"D-{po}",
            sku=sku,
            uom_code="EA",
            movement_code=code,
            qty_decimal=str(qty),
            ts_utc=T0,
        )


def approve(
    s: Stack,
    staged: StagedOperationProposal,
    t_open: datetime,
    *,
    who: str = "cfo",
    wait_s: float = 6.0,
    ttl_s: float = 120.0,
) -> tuple[str, SignedLedgerCommand, datetime, PolicyVerdict]:
    """Legitimate human path: enqueue, open, wait, sign over the real Charter hash, approve."""
    queue: ApprovalQueue = s["queue"]
    _, record_id, verdict = queue.submit(staged, now_utc=t_open)
    queue.open_for_review(record_id, s[who].principal_id, now_utc=t_open)
    t_sign = t_open + timedelta(seconds=wait_s)
    proof = sign_human_approval(
        approver_keypair=s[who],
        staged=staged,
        charter_hash_sha256=s["charter"].charter_hash(),
        reason_code="REVISADO",
        issued_at_utc=t_sign,
        ttl_seconds=ttl_s,
    )
    command = queue.approve_and_build_command(
        record_id, auth_proof=proof, confirmed_exposure_minor=staged.computed_exposure_minor, now_utc=t_sign
    )
    return record_id, command, t_sign, verdict


def post_bill(
    s: Stack, staged: StagedOperationProposal, t_open: datetime, *, who: str = "cfo"
) -> tuple[WritebackOutcome, datetime]:
    """Legitimate end-to-end posting through the single execution entry point."""
    _, command, t_sign, _ = approve(s, staged, t_open, who=who)
    return s["wb"].execute(command, now_utc=t_sign), t_sign


# -- site seam helpers ----------------------------------------------------------------------


def yard() -> YardTelemetryPayload:
    return YardTelemetryPayload(
        truck_license_plate="AB123CD",
        carrier_id="CARRIER-01",
        geofence_id="GATE-01",
        is_transponder_active=True,
        optical_plate_scan_match=True,
        scale_weight_grams=18_500_000,
    )


def device_event(
    event_id: str,
    delivery_id: str,
    po_number: str,
    event_type: SiteEventType,
    ts: datetime,
    payload: SiteEventPayload | None = None,
    *,
    site_id: str = "DC-01",
    max_age_seconds: int = 300,
) -> SiteToServerEnvelope:
    """An event as a handheld or a yard sensor emits it: signed with the device key, no gateway metadata."""
    return SiteToServerEnvelope.sign_as_device(
        device_key=DEVICE_KEY,
        event_id=event_id,
        site_id=site_id,
        delivery_id=delivery_id,
        po_number=po_number,
        event_type=event_type,
        event_ts_utc=ts,
        payload=payload if payload is not None else yard(),
        max_age_seconds=max_age_seconds,
    )


YARD_STEPS = (
    SiteEventType.GATE_ARRIVED,
    SiteEventType.WEIGHED_IN,
    SiteEventType.UNLOADING,
    SiteEventType.BLOCKED_103,
)


def walk_to_blocked_103(
    site: SiteEdgeNode,
    *,
    delivery_id: str,
    po_number: str,
    t_start: datetime,
    prefix: str,
    break_glass: BreakGlassPayload | None = None,
    upto: SiteEventType = SiteEventType.BLOCKED_103,
) -> None:
    """Gate, weighbridge, unloading and blocked receipt, one minute apart, starting at `t_start` + 1 min."""
    for index, event_type in enumerate(YARD_STEPS, start=1):
        when = t_start + timedelta(minutes=index)
        event = device_event(f"{prefix}-{index:03d}", delivery_id, po_number, event_type, when, site_id=site.site_id)
        permit = break_glass if event_type == SiteEventType.BLOCKED_103 else None
        site.ingest_event(event, now_utc=when, break_glass=permit)
        if event_type == upto:
            return


def blind_count(
    challenge: BlindCountChallenge, pallets: list[tuple[str, str]], *, bin_location: str = "Q-01"
) -> BlindCountPayload:
    """A blind count answering a server challenge; `pallets` are (sku, counted) pairs, one per pallet."""
    return BlindCountPayload(
        challenge_id=challenge.challenge_id,
        challenge_nonce=challenge.nonce,
        challenge_hmac=challenge.server_hmac,
        bin_location=bin_location,
        rf_device_id="RF-01",
        counter_badge_id="OP-001",
        lines=tuple(BlindCountLine(sku=sku, uom_code="EA", counted_decimal=counted) for sku, counted in pallets),
    )


def open_po(s: Stack, po: str, lines: tuple[tuple[str, str, int], ...], *, supplier: str = SUPPLIER_A) -> None:
    """Register (sku, ordered, price) lines and open the PO as if its draft were already in the ERP."""
    for sku, ordered, price in lines:
        s["sub"].register_po_line(
            po_number=po, supplier_tax_id=supplier, sku=sku, uom_code="EA", ordered_qty=ordered, unit_price_minor=price
        )
    s["sub"].mark_po_open(po, erp_external_id=f"ERP-PO-{po}")


def issue_challenge(
    s: Stack,
    challenge_id: str,
    delivery_id: str,
    po_number: str,
    expected: str,
    *,
    sku: str = "SKU-1",
    bin_location: str = "Q-01",
    issued_at: datetime = T0,
    valid_hours: float = 8.0,
) -> BlindCountChallenge:
    """The server issues a blind-count challenge; the expected quantity stays on the server."""
    return s["sub"].issue_blind_challenge(
        challenge_id=challenge_id,
        delivery_id=delivery_id,
        po_number=po_number,
        bin_location=bin_location,
        sku=sku,
        uom_code="EA",
        expected_qty_decimal=expected,
        issued_at_utc=issued_at,
        expires_at_utc=issued_at + timedelta(hours=valid_hours),
    )


def ordered_po(
    s: Stack, po: str, lines: tuple[tuple[str, str, int], ...], *, when: datetime = T0, supplier: str = SUPPLIER_A
) -> WritebackOutcome:
    """Create a PO the governed way: staged as a draft, cleared by the queue (T1) and applied in the ERP."""
    staged = s["sub"].stage_draft_po_command(
        po_number=po, supplier_tax_id=supplier, lines=[(sku, "EA", ordered, price) for sku, ordered, price in lines]
    )
    route, command, _ = s["queue"].submit(staged, now_utc=when)
    if route != "STRAIGHT_THROUGH":
        raise AssertionError(f"draft PO {po} was routed {route}")
    return s["wb"].execute(command, now_utc=when)


def site_receive(
    s: Stack,
    po: str,
    delivery_id: str,
    qty: str,
    *,
    sku: str = "SKU-1",
    start: datetime = T0,
    prefix: str | None = None,
):
    """Receive `qty` through the site: challenge, yard walk, blind count and drain. Returns the last disposition."""
    tag = prefix or delivery_id
    challenge = issue_challenge(s, f"CH-{tag}", delivery_id, po, qty, sku=sku, issued_at=start)
    walk_to_blocked_103(s["site"], delivery_id=delivery_id, po_number=po, t_start=start, prefix=tag)
    counted_at = start + timedelta(minutes=10)
    count = device_event(
        f"{tag}-CNT", delivery_id, po, SiteEventType.BLIND_COUNT, counted_at, blind_count(challenge, [(sku, qty)])
    )
    s["site"].ingest_event(count, now_utc=counted_at)
    return s["site"].drain_outbox(s["sub"], now_utc=counted_at + timedelta(minutes=1))[-1]
