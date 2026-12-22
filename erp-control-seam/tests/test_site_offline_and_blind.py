"""Site seam end to end: offline outbox and hash chain, blind count, scrap, quarantine and break-glass.

Also holds two subledger scenarios that share this night-shift fixture: concurrent over-billing
and the rollback of a draft PO across a restart.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from erp_control_seam.crypto import PublicKeyRegistry
from erp_control_seam.erp_bridge import WritebackExecutionError
from erp_control_seam.flexible_edge import DeterministicXmlParser
from erp_control_seam.site_edge import (
    DockProfile,
    SiteEdgeNode,
    SiteGuardrailError,
    classify_quarantine,
    erlang_c,
)
from erp_control_seam.subledger import MasterCatalog, OperationalSubledger, SkuMaster, SubledgerInvariantError
from erp_control_seam.wire import (
    BlindCountChallenge,
    BreakGlassPayload,
    Return124Payload,
    ScrapPayload,
    ServerDisposition,
    SiteEventType,
    SiteToServerEnvelope,
)

from stack import (
    CHAL_KEY,
    DOCK,
    SITE_KEY,
    SUPPLIER_A,
    Stack,
    blind_count,
    close_stack,
    device_event,
    issue_challenge,
    make_catalog,
    make_site,
    make_stack,
    open_po,
    walk_to_blocked_103,
)
from stack import yard as _yard

T0 = datetime(2026, 11, 18, 2, 30, 0, tzinfo=timezone.utc)  # night shift
COUNT, RETURN, SCRAP = SiteEventType.BLIND_COUNT, SiteEventType.RETURN_124, SiteEventType.SCRAP


def _walk_to_blocked_103(
    site: SiteEdgeNode,
    *,
    delivery_id: str,
    po_number: str,
    t_start: datetime,
    prefix: str,
    break_glass: BreakGlassPayload | None = None,
) -> None:
    """Kept under this name for the audit's PoC scripts, which import it from this module."""
    walk_to_blocked_103(
        site, delivery_id=delivery_id, po_number=po_number, t_start=t_start, prefix=prefix, break_glass=break_glass
    )


@pytest.fixture()
def s(tmp_path: Path):
    stack = make_stack(tmp_path, quarantine_capacity=3)
    try:
        yield stack
    finally:
        close_stack(stack)


def _site_code(action) -> str:
    with pytest.raises(SiteGuardrailError) as exc:
        action()
    return exc.value.code


def _send(stack: Stack, event_id: str, delivery: str, po: str, event_type: SiteEventType, minute: int, payload=None):
    when = T0 + timedelta(minutes=minute)
    return stack["site"].ingest_event(device_event(event_id, delivery, po, event_type, when, payload), now_utc=when)


def _returned(qty: str, sku: str = "SKU-1") -> Return124Payload:
    return Return124Payload(
        sku=sku, uom_code="EA", rejected_decimal=qty, inspector_badge_id="QA-01", carrier_ack_sha256="b" * 64
    )


def _scrapped(units: str, grams: int, sku: str = "SKU-1") -> ScrapPayload:
    return ScrapPayload(
        sku=sku,
        uom_code="EA",
        units_decimal=units,
        scale_measured_grams=grams,
        operator_badge_id="OP-07",
        reason_code="DAMAGED_IN_TRANSIT",
        photo_sha256="c" * 64,
    )


def test_offline_night_shift_outbox_hash_chain_and_mass_conservation(s: Stack) -> None:
    sub = s["sub"]
    open_po(s, "PO-NIGHT", (("SKU-1", "100", 1000), ("SKU-2", "50", 2000)))
    # Challenges issued before the WAN outage: one per SKU, each with its own expected quantity.
    first = issue_challenge(s, "CH-N1", "DEL-N1", "PO-NIGHT", "100", issued_at=T0)
    second = issue_challenge(s, "CH-N2", "DEL-N1", "PO-NIGHT", "50", sku="SKU-2", bin_location="Q-02", issued_at=T0)

    s["site"].link_online = False  # the link drops at 02:30
    walk_to_blocked_103(s["site"], delivery_id="DEL-N1", po_number="PO-NIGHT", t_start=T0, prefix="EVN")
    _send(s, "EVN-005", "DEL-N1", "PO-NIGHT", RETURN, 10, _returned("20"))  # a damaged pallet goes back
    _send(s, "EVN-006", "DEL-N1", "PO-NIGHT", COUNT, 11, blind_count(first, [("SKU-1", "80")]))
    _send(s, "EVN-007", "DEL-N1", "PO-NIGHT", COUNT, 12, blind_count(second, [("SKU-2", "50")], bin_location="Q-02"))
    assert sub.line_balances("PO-NIGHT", "SKU-1")["105_net"] == Decimal("0")  # nothing reached the server yet
    assert _site_code(lambda: s["site"].drain_outbox(sub, now_utc=T0 + timedelta(minutes=13))) == "LINK_OFFLINE"

    s["site"].close()  # the site process restarts before the link comes back
    s["site"] = site = make_site(s["dir"] / "site.sqlite3", supervisor_keys=s["sup_keys"], quarantine_capacity=3)
    queued = site.pending_outbox()
    assert [envelope.seq_no for envelope in queued] == [1, 2, 3, 4, 5, 6, 7]
    assert all(envelope.offline_buffered for envelope in queued)

    with pytest.raises(SubledgerInvariantError) as out_of_order:
        sub.ingest_site_envelope(queued[1], now_utc=T0 + timedelta(hours=3))  # 2 before 1
    assert out_of_order.value.code == "SITE_CHAIN_BROKEN"

    dispositions = site.drain_outbox(sub, now_utc=T0 + timedelta(hours=3))
    assert [d.delivery_state for d in dispositions[4:]] == [None, None, "READY_FOR_SERVER_105"]
    assert site.pending_outbox() == [] and site.quarantine_occupancy() == 0
    sku_1, sku_2 = sub.line_balances("PO-NIGHT", "SKU-1"), sub.line_balances("PO-NIGHT", "SKU-2")
    assert (sku_1["103_net"], sku_1["105_net"], sku_1["124_net"]) == (Decimal("100"), Decimal("80"), Decimal("20"))
    assert (sku_2["103_net"], sku_2["105_net"]) == (Decimal("50"), Decimal("50"))

    def move(event_id: str, code: str, qty: str) -> None:
        sub.record_movement(
            event_id=event_id,
            po_number="PO-NIGHT",
            delivery_id="DEL-N1",
            sku="SKU-1",
            uom_code="EA",
            movement_code=code,
            qty_decimal=qty,
            ts_utc=T0 + timedelta(hours=4),
        )

    with pytest.raises(SubledgerInvariantError) as over_release:
        move("OVER-105", "105", "1")
    assert over_release.value.code == "MASS_CONSERVATION_BREACH"
    with pytest.raises(SubledgerInvariantError) as wrong_return:
        move("OVER-122", "122", "81")
    assert wrong_return.value.code == "MOVEMENT_TYPE_ERROR"


def test_a_held_count_is_released_only_by_a_new_count(s: Stack) -> None:
    site, sub = s["site"], s["sub"]
    open_po(s, "PO-SCR", (("SKU-1", "100", 1000),))
    challenge = issue_challenge(s, "CH-SCR", "DEL-SCR", "PO-SCR", "100", issued_at=T0)
    walk_to_blocked_103(site, delivery_id="DEL-SCR", po_number="PO-SCR", t_start=T0, prefix="SCR")
    _send(s, "SCR-005", "DEL-SCR", "PO-SCR", COUNT, 10, blind_count(challenge, [("SKU-1", "90")]))
    held = site.drain_outbox(sub, now_utc=T0 + timedelta(minutes=11))[-1]
    assert held.delivery_state == "DISCREPANCY_HOLD" and sub.line_balances("PO-SCR", "SKU-1")["105_net"] == 0

    # 10 units of 500 g weigh 5,000 g; a scale reading of 5,500 g is not ten units.
    too_heavy = lambda: _send(s, "SCR-006", "DEL-SCR", "PO-SCR", SCRAP, 12, _scrapped("10", 5_500))  # noqa: E731
    assert _site_code(too_heavy) == "SCRAP_WEIGHT_PARITY_FAILED"
    unknown = lambda: _send(s, "SCR-006", "DEL-SCR", "PO-SCR", SCRAP, 12, _scrapped("1", 500, sku="SKU-9"))  # noqa: E731
    assert _site_code(unknown) == "UNKNOWN_CATALOG_SKU"

    # The scrap explains the ten missing units, and still releases nothing by itself.
    _send(s, "SCR-006", "DEL-SCR", "PO-SCR", SCRAP, 12, _scrapped("10", 5_050))
    assert site.get_delivery_state("DEL-SCR")["state"] == "SCRAP_RECORDED"
    (after_scrap,) = site.drain_outbox(sub, now_utc=T0 + timedelta(minutes=13))
    assert (after_scrap.outcome, after_scrap.delivery_state) == ("APPLIED", "DISCREPANCY_HOLD")
    assert sub.line_balances("PO-SCR", "SKU-1")["105_net"] == 0 and site.quarantine_occupancy() == 1

    recount = issue_challenge(s, "CH-SCR-2", "DEL-SCR", "PO-SCR", "100", issued_at=T0 + timedelta(minutes=14))
    _send(s, "SCR-007", "DEL-SCR", "PO-SCR", COUNT, 15, blind_count(recount, [("SKU-1", "90")]))
    (released,) = site.drain_outbox(sub, now_utc=T0 + timedelta(minutes=16))
    assert released.delivery_state == "READY_FOR_SERVER_105" and site.quarantine_occupancy() == 0
    balances = sub.line_balances("PO-SCR", "SKU-1")
    assert (balances["103_net"], balances["105_net"], balances["555_net"]) == (
        Decimal("100"),
        Decimal("90"),
        Decimal("10"),
    )
    keys = s["conn"].execute("SELECT event_id FROM physical_movements ORDER BY id").fetchall()
    assert [key for (key,) in keys] == [
        "DC-01:SCR-006:L0:103:SKU-1",
        "DC-01:SCR-006:L0:555:SKU-1",
        "DC-01:SCR-007:L0:103:SKU-1",
        "DC-01:SCR-007:L0:105:SKU-1",
    ]
    with pytest.raises(SubledgerInvariantError) as over_scrap:  # scrap never exceeds what is blocked
        sub.record_movement(
            event_id="SCR-X",
            po_number="PO-SCR",
            delivery_id="DEL-SCR",
            sku="SKU-1",
            uom_code="EA",
            movement_code="555",
            qty_decimal="1",
            ts_utc=T0,
        )
    assert over_scrap.value.code == "MASS_CONSERVATION_BREACH"


def test_removals_cannot_invent_a_delivery_nor_reveal_the_expected_quantity(s: Stack) -> None:
    """A device that holds only the device key: what it can do with returns and scrap."""
    site, sub = s["site"], s["sub"]
    open_po(s, "PO-RM", (("SKU-1", "200", 1000),))

    def verdict_of(event_id: str, delivery: str, event_type: SiteEventType, minute: int, payload) -> ServerDisposition:
        _send(s, event_id, delivery, "PO-RM", event_type, minute, payload)
        return site.drain_outbox(sub, now_utc=T0 + timedelta(minutes=minute))[-1]

    # A delivery the server never announced: returning "its" goods would use up the whole purchase order.
    walk_to_blocked_103(site, delivery_id="DEL-FANTASMA", po_number="PO-RM", t_start=T0, prefix="FAN")
    invented = verdict_of("FAN-005", "DEL-FANTASMA", RETURN, 10, _returned("100"))
    assert (invented.outcome, invented.reject_code) == ("REJECTED", "REMOVAL_WITHOUT_CHALLENGE")
    assert sub.receivable_quantity("PO-RM", "SKU-1", "EA") == Decimal("200")

    # A real delivery of 100: the device counts 60 and then scraps one unit at a time, watching the verdicts.
    challenge = issue_challenge(s, "CH-RM", "DEL-RM", "PO-RM", "100", issued_at=T0)
    walk_to_blocked_103(site, delivery_id="DEL-RM", po_number="PO-RM", t_start=T0 + timedelta(minutes=20), prefix="RM")
    short = verdict_of("RM-005", "DEL-RM", COUNT, 30, blind_count(challenge, [("SKU-1", "60")]))
    assert short.delivery_state == "DISCREPANCY_HOLD"
    seen = {verdict_of(f"RM-S{n:02d}", "DEL-RM", SCRAP, 31 + n, _scrapped("1", 500)).delivery_state for n in range(45)}
    assert seen == {"DISCREPANCY_HOLD"}  # no verdict ever flips: nothing to learn at the 40th unit
    balances = sub.line_balances("PO-RM", "SKU-1")
    assert (balances["105_net"], balances["555_net"]) == (Decimal("0"), Decimal("45"))

    # And it cannot remove more than was announced for the delivery, even with room left on the PO.
    too_much = verdict_of("RM-R01", "DEL-RM", RETURN, 80, _returned("56"))
    assert (too_much.outcome, too_much.reject_code) == ("REJECTED", "REMOVAL_EXCEEDS_EXPECTED")
    assert sub.line_balances("PO-RM", "SKU-1")["124_net"] == Decimal("0")


def test_blind_count_tolerance_is_a_server_setting(tmp_path: Path) -> None:
    sub = OperationalSubledger(
        tmp_path / "tolerant.sqlite3",
        catalog=make_catalog(),
        site_gateway_key=SITE_KEY,
        challenge_secret=CHAL_KEY,
        blind_count_tolerance_pct=Decimal("0.02"),
    )
    site = make_site(tmp_path / "site.sqlite3", supervisor_keys=PublicKeyRegistry())
    stack: Stack = {"sub": sub, "site": site}
    try:
        open_po(stack, "PO-TOL", (("SKU-1", "200", 1000),))
        for n, (counted, expected_state, released) in enumerate(
            (("99", "READY_FOR_SERVER_105", "99"), ("97", "DISCREPANCY_HOLD", "0"))
        ):
            delivery = f"DEL-TOL-{n}"
            challenge = issue_challenge(stack, f"CH-TOL-{n}", delivery, "PO-TOL", "100", issued_at=T0)
            walk_to_blocked_103(site, delivery_id=delivery, po_number="PO-TOL", t_start=T0, prefix=f"TOL{n}")
            _send(stack, f"TOL{n}-005", delivery, "PO-TOL", COUNT, 10, blind_count(challenge, [("SKU-1", counted)]))
            verdict = site.drain_outbox(sub, now_utc=T0 + timedelta(minutes=11))[-1]
            assert verdict.delivery_state == expected_state
            assert sub.line_balances("PO-TOL", "SKU-1", delivery_id=delivery)["105_net"] == Decimal(released)
    finally:
        site.close()
        sub.close()


def test_challenge_lifecycle_rejections_are_dead_lettered_with_their_code(s: Stack) -> None:
    site, sub = s["site"], s["sub"]
    open_po(s, "PO-LC", (("SKU-1", "100", 1000),))
    open_po(s, "PO-LC2", (("SKU-1", "100", 1000),))
    voided = issue_challenge(s, "CH-LC-A", "DEL-LC", "PO-LC", "10", issued_at=T0)
    current = issue_challenge(s, "CH-LC-B", "DEL-LC", "PO-LC", "10", issued_at=T0)  # voids CH-LC-A
    not_yet = issue_challenge(s, "CH-LC-C", "DEL-LC2", "PO-LC", "10", issued_at=T0 + timedelta(hours=1))
    issue_challenge(s, "CH-LC-D", "DEL-LC3", "PO-LC2", "10", issued_at=T0)  # this delivery arrives under PO-LC
    stranger = BlindCountChallenge.mint(
        challenge_secret=CHAL_KEY,
        challenge_id="CH-NOWHERE",
        delivery_id="DEL-LC",
        bin_location="Q-01",
        sku="SKU-1",
        uom_code="EA",
        nonce="0123456789abcdef",
        issued_at_utc=T0,
        expires_at_utc=T0 + timedelta(hours=8),
    )
    with pytest.raises(SubledgerInvariantError) as twice:
        issue_challenge(s, "CH-LC-B", "DEL-LC9", "PO-LC", "10", issued_at=T0)
    assert twice.value.code == "BLIND_CHALLENGE_ALREADY_ISSUED"

    for delivery, prefix in (("DEL-LC", "LC"), ("DEL-LC2", "LD"), ("DEL-LC3", "LE")):
        walk_to_blocked_103(site, delivery_id=delivery, po_number="PO-LC", t_start=T0, prefix=prefix)
    site.drain_outbox(sub, now_utc=T0 + timedelta(minutes=5))

    def verdict_of(event_id: str, delivery: str, event_type: SiteEventType, minute: int, payload) -> ServerDisposition:
        _send(s, event_id, delivery, "PO-LC", event_type, minute, payload)
        return site.drain_outbox(sub, now_utc=T0 + timedelta(minutes=minute))[-1]

    verdicts = [
        verdict_of("LC-C1", "DEL-LC", COUNT, 10, blind_count(voided, [("SKU-1", "10")])),
        verdict_of("LC-C2", "DEL-LC", COUNT, 11, blind_count(stranger, [("SKU-1", "10")])),
        verdict_of("LD-C1", "DEL-LC2", COUNT, 12, blind_count(not_yet, [("SKU-1", "10")])),
        verdict_of("LE-R1", "DEL-LC3", RETURN, 13, _returned("5")),
        verdict_of("LC-C3", "DEL-LC", COUNT, 14, blind_count(current, [("SKU-1", "10")])),
    ]
    assert [(v.outcome, v.reject_code) for v in verdicts] == [
        ("REJECTED", "BLIND_CHALLENGE_REPLAY"),
        ("REJECTED", "UNKNOWN_BLIND_CHALLENGE"),
        ("REJECTED", "BLIND_CHALLENGE_NOT_YET_VALID"),
        ("REJECTED", "DELIVERY_PO_MISMATCH"),
        ("APPLIED", None),
    ]
    assert sub.line_balances("PO-LC", "SKU-1")["105_net"] == Decimal("10")

    # An envelope whose payload does not match its event is refused by the node and, if a gateway
    # ever sealed one, dead-lettered by the server.
    mismatched = device_event("LC-BAD", "DEL-LC2", "PO-LC", COUNT, T0 + timedelta(minutes=20))  # yard payload
    assert _site_code(lambda: site.ingest_event(mismatched, now_utc=T0 + timedelta(minutes=20))) == "WRONG_PAYLOAD"
    last = site.drain_outbox(sub, now_utc=T0 + timedelta(minutes=20))
    assert last == []
    chain = s["conn"].execute("SELECT last_seq_no, last_event_hash FROM site_chain_state").fetchone()
    sealed = SiteToServerEnvelope.seal_as_gateway(
        site_gateway_key=SITE_KEY,
        source=mismatched,
        offline_buffered=False,
        seq_no=chain[0] + 1,
        prev_event_hash=chain[1],
    )
    assert sub.ingest_site_envelope(sealed, now_utc=T0 + timedelta(minutes=21)) == ["ENVELOPE_REJECTED:WRONG_PAYLOAD"]
    with pytest.raises(SubledgerInvariantError) as unknown:
        sub.site_disposition("DC-01", 999)
    assert unknown.value.code == "UNKNOWN_SITE_ENVELOPE"


def test_site_state_machine_and_disposition_guards(s: Stack) -> None:
    site, sub = s["site"], s["sub"]
    untuned = _yard().model_copy(update={"is_transponder_active": False, "optical_plate_scan_match": False})
    guards = [
        (lambda: _send(s, "G-1", "DEL-G", "PO-G", SiteEventType.GATE_ARRIVED, 1, untuned), "DUAL_SENSOR_FAILURE"),
        (lambda: _send(s, "G-1", "DEL-G", "PO-G", SiteEventType.UNLOADING, 1), "ILLEGAL_TRANSITION"),
        (lambda: _send(s, "G-1", "DEL-G", "PO-G", SiteEventType.DEPART, 1), "NO_DEPARTURE_WITHOUT_103"),
        (lambda: _send(s, "G-1", "DEL-G", "PO-G", RETURN, 1, _returned("1")), "ILLEGAL_TRANSITION"),
    ]
    for action, expected in guards:
        assert _site_code(action) == expected
    assert site.get_delivery_state("DEL-G") is None  # a refused event announces nothing

    walk_to_blocked_103(site, delivery_id="DEL-G", po_number="PO-G", t_start=T0, prefix="G")
    _send(s, "G-DEP", "DEL-G", "PO-G", SiteEventType.DEPART, 6)
    after = [
        (lambda: _send(s, "G-DEP2", "DEL-G", "PO-G", SiteEventType.DEPART, 7), "ALREADY_DEPARTED"),
        (lambda: _send(s, "G-DEP", "DEL-G", "PO-G", SiteEventType.DEPART, 7), "REPLAY_BLOCKED"),
        (lambda: _send(s, "G-X1", "DEL-G", "PO-OTRA", RETURN, 7, _returned("1")), "PO_BINDING_MISMATCH"),
        (lambda: _send(s, "G-X2", "DEL-G", "PO-G", RETURN, 5, _returned("1")), "TIMESTAMP_NON_MONOTONIC"),
    ]
    for action, expected in after:
        assert _site_code(action) == expected

    first, *_ = site.pending_outbox()
    sub.ingest_site_envelope(first, now_utc=T0 + timedelta(minutes=8))
    genuine = sub.site_disposition("DC-01", 1)
    elsewhere = ServerDisposition.mint(
        site_gateway_key=SITE_KEY,
        site_id="DC-99",
        seq_no=1,
        event_id=genuine.event_id,
        delivery_id=genuine.delivery_id,
        envelope_hash=genuine.envelope_hash,
        outcome="APPLIED",
        reject_code=None,
        delivery_state=None,
    )
    other_content = ServerDisposition.mint(
        site_gateway_key=SITE_KEY,
        site_id="DC-01",
        seq_no=1,
        event_id=genuine.event_id,
        delivery_id=genuine.delivery_id,
        envelope_hash="f" * 64,
        outcome="APPLIED",
        reject_code=None,
        delivery_state=None,
    )
    assert _site_code(lambda: site.apply_server_disposition(elsewhere)) == "DISPOSITION_SITE_MISMATCH"
    assert _site_code(lambda: site.apply_server_disposition(other_content)) == "DISPOSITION_BINDING_MISMATCH"
    assert site.apply_server_disposition(genuine) is True
    assert len(site.pending_outbox()) == 4


def test_erlang_c_and_littles_law_classify_docks_and_floor(tmp_path: Path) -> None:
    rho, p_wait, wq_hours = erlang_c(2.0, 2, 2.0)  # a = 1 Erlang on 2 docks
    assert (rho, round(p_wait, 6), round(wq_hours, 6)) == (0.5, 0.333333, 0.166667)
    rho, p_wait, wq_hours = erlang_c(2.0, 3, 1.0)  # a = 2 Erlang on 3 docks: the textbook 4/9
    assert (round(rho, 4), round(p_wait, 4), round(wq_hours, 4)) == (0.6667, 0.4444, 0.4444)
    assert erlang_c(5.0, 2, 2.0) == (1.25, 1.0, math.inf)

    def state(profile: DockProfile, *, buffer: int, occupants: int) -> str:
        return classify_quarantine(profile=profile, buffer_positions=buffer, current_occupants=occupants).state

    congested = DockProfile(lam_per_h=3.8, docks=2, service_rate_per_h=2.0, resolution_h=1.0, retention_rate=0.1)
    flooding = DockProfile(lam_per_h=8.0, docks=5, service_rate_per_h=2.0, resolution_h=2.0, retention_rate=0.5)
    collapsed = DockProfile(lam_per_h=5.0, docks=2, service_rate_per_h=2.0, resolution_h=2.0, retention_rate=0.25)
    assert state(DOCK, buffer=4, occupants=1) == "OPERATIONAL"
    assert state(DOCK, buffer=1, occupants=2) == "FLOOR_OVERFLOW"  # more deliveries than positions
    assert state(flooding, buffer=4, occupants=0) == "FLOOR_OVERFLOW"  # Little: 8 * 0.5 * 2 h = 8 > 4
    assert state(congested, buffer=10, occupants=0) == "FRONTIER_STRESS"  # W_q = 4.6 h, far above 0.5 h
    assert state(collapsed, buffer=10, occupants=0) == "DOCK_COLLAPSE"
    with pytest.raises(ValueError):
        DockProfile(lam_per_h=1.0, docks=0, service_rate_per_h=2.0, resolution_h=1.0, retention_rate=0.1)
    with pytest.raises(ValueError):
        DockProfile(lam_per_h=1.0, docks=1, service_rate_per_h=2.0, resolution_h=1.0, retention_rate=1.5)

    # The classification is the admission check: with collapsed docks an empty floor still needs a permit.
    node = make_site(tmp_path / "collapsed.sqlite3", supervisor_keys=PublicKeyRegistry(), dock_profile=collapsed)
    try:
        metrics = node.quarantine_metrics()
        assert (metrics.state, metrics.p_wait, metrics.break_glass_required) == ("DOCK_COLLAPSE", 1.0, True)
        blocked = lambda: walk_to_blocked_103(  # noqa: E731
            node, delivery_id="DEL-C", po_number="PO-C", t_start=T0, prefix="C"
        )
        assert _site_code(blocked) == "QUARANTINE_FLOOR_OVERFLOW"
        assert node.quarantine_occupancy() == 0
    finally:
        node.close()


def test_toctou_concurrent_overbilling_and_post_bill_106_reversal_blocked(tmp_path: Path) -> None:
    """Two concurrently staged bills exceeding net 105 and post-bill 106/122 reversals fail closed."""
    catalog = MasterCatalog()
    catalog.add_sku(SkuMaster("SKU-A", "EA", 1_000, 500))
    catalog.add_supplier("76.123.456-7", "Proveedor")

    sub = OperationalSubledger(
        tmp_path / "sub_toctou.sqlite3",
        catalog=catalog,
        site_gateway_key=SITE_KEY,
        challenge_secret=CHAL_KEY,
    )
    try:
        sub.register_po_line(
            po_number="PO-T",
            supplier_tax_id="76.123.456-7",
            sku="SKU-A",
            uom_code="EA",
            ordered_qty="100",
            unit_price_minor=1_000,
        )
        sub.mark_po_open("PO-T", erp_external_id="ERP-PO-T")
        sub.record_movement(
            event_id="T103",
            po_number="PO-T",
            delivery_id="D1",
            sku="SKU-A",
            uom_code="EA",
            movement_code="103",
            qty_decimal="100",
            ts_utc=T0,
        )
        sub.record_movement(
            event_id="T105",
            po_number="PO-T",
            delivery_id="D1",
            sku="SKU-A",
            uom_code="EA",
            movement_code="105",
            qty_decimal="100",
            ts_utc=T0,
        )

        parser = DeterministicXmlParser()
        xml1 = "<Document><DocType>VENDOR_INVOICE</DocType><SupplierTaxId>76.123.456-7</SupplierTaxId><PoNumber>PO-T</PoNumber><DocNumber>DTE-1</DocNumber><Currency>USD</Currency><Lines><Line><Sku>SKU-A</Sku><Qty>60</Qty><Uom>EA</Uom><UnitPriceMinor>1000</UnitPriceMinor></Line></Lines></Document>"
        xml2 = "<Document><DocType>VENDOR_INVOICE</DocType><SupplierTaxId>76.123.456-7</SupplierTaxId><PoNumber>PO-T</PoNumber><DocNumber>DTE-2</DocNumber><Currency>USD</Currency><Lines><Line><Sku>SKU-A</Sku><Qty>60</Qty><Uom>EA</Uom><UnitPriceMinor>1000</UnitPriceMinor></Line></Lines></Document>"

        # Both pass initial staging because neither is posted yet (classic TOCTOU window)
        staged1 = sub.stage_three_way_match(parser.parse_dte_xml(xml1))
        staged2 = sub.stage_three_way_match(parser.parse_dte_xml(xml2))

        # First bill reserves its 60 units and then posts (60 <= 100)
        sub.reserve_bill(staged1, T0 + timedelta(minutes=1))
        sub.settle_bill(staged1.idempotency_key)

        # Second bill MUST fail TOCTOU_OVERBILLING_REJECTED at reservation time (60 + 60 > 100)
        with pytest.raises(SubledgerInvariantError) as exc_toctou:
            sub.reserve_bill(staged2, T0 + timedelta(minutes=2))
        assert exc_toctou.value.code == "TOCTOU_OVERBILLING_REJECTED"

        # Reversing 50 units of 105 via 106 (leaving 50 < 60 billed) MUST fail ALREADY_BILLED_STOCK_LOCKED
        with pytest.raises(SubledgerInvariantError) as exc_rev:
            sub.record_movement(
                event_id="T106-BAD",
                po_number="PO-T",
                delivery_id="D1",
                sku="SKU-A",
                uom_code="EA",
                movement_code="106",
                qty_decimal="50",
                ts_utc=T0 + timedelta(minutes=3),
            )
        assert exc_rev.value.code == "ALREADY_BILLED_STOCK_LOCKED"

        # Reversing only unbilled excess (40 units, leaving 60 == 60 billed) is legally allowed
        sub.record_movement(
            event_id="T106-OK",
            po_number="PO-T",
            delivery_id="D1",
            sku="SKU-A",
            uom_code="EA",
            movement_code="106",
            qty_decimal="40",
            ts_utc=T0 + timedelta(minutes=4),
        )
        assert sub.line_balances("PO-T", "SKU-A")["105_net"] == Decimal("60.0000")
    finally:
        sub.close()


def test_cross_restart_draft_po_rollback_is_append_only_and_immutable(tmp_path: Path) -> None:
    first = make_stack(tmp_path)
    try:
        staged = first["sub"].stage_draft_po_command(
            po_number="PO-RB-1", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "10", 1000)]
        )
        mode, cmd, _ = first["queue"].submit(staged, now_utc=T0)
        assert mode == "STRAIGHT_THROUGH"
        res = first["wb"].execute(cmd, now_utc=T0)
        assert res.applied and not res.idempotent_skip
    finally:
        close_stack(first)

    # A brand-new process: every component is rebuilt over the same SQLite files.
    restarted = make_stack(tmp_path, reuse=first)
    try:
        wb, audit = restarted["wb"], restarted["audit"]
        rolled = wb.rollback_draft(cmd.idempotency_key, reason="BUYER_CANCELLED_DUP", now_utc=T0 + timedelta(minutes=5))
        assert rolled == res.external_id
        entry = audit.get(cmd.idempotency_key)
        assert (entry["status"], entry["rollback_reason"]) == ("ROLLED_BACK", "BUYER_CANCELLED_DUP")
        assert audit.count_entries() == 1  # the audit row is never deleted
        assert restarted["erp"].find_by_origin(cmd.erp_external_ref)["status"] == "CANCELLED"

        # Repeating the rollback is harmless; replaying the rolled-back command is refused.
        assert wb.rollback_draft(cmd.idempotency_key, reason="OTRA_VEZ", now_utc=T0 + timedelta(minutes=6)) == rolled
        assert audit.get(cmd.idempotency_key)["rollback_reason"] == "BUYER_CANCELLED_DUP"
        with pytest.raises(WritebackExecutionError) as exc_replay:
            wb.execute(cmd, now_utc=T0 + timedelta(minutes=6))
        assert exc_replay.value.code == "ROLLED_BACK_KEY_IMMUTABLE"
    finally:
        close_stack(restarted)
