"""The edges of the adapters: every refusal and every fallback that the main suites do not reach."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from erp_control_seam.adapters.level0.canonical import open_canonical
from erp_control_seam.adapters.level0.contract import Level0Error, Level0Options, Level0Sources
from erp_control_seam.adapters.level0.netsuite import NetSuiteSavedSearchNormalizer
from erp_control_seam.adapters.level0.p2p_assertions import run_p2p_assertions
from erp_control_seam.adapters.live.base import UNLINKED_PO, MasterData
from erp_control_seam.adapters.live.netsuite import NETSUITE_CAPABILITIES, NetSuiteConnector
from erp_control_seam.adapters.live.origin import encode_origin
from erp_control_seam.adapters.money import MoneyError, to_minor
from erp_control_seam.adapters.port import LedgerOutcomeUnknown, LedgerReadError, ParityPolicy

from fakes.netsuite import MASTER, NetSuiteKit
from ledger_flows import approved_bill, books, code, draft
from stack import T0, close_stack, make_stack

US = Level0Options(date_format="MDY")
PO_HEADER = "Internal ID,Document Number,Date,Name: Internal ID,Item: Internal ID,Quantity,Item Rate,Amount,Currency"
BILL_HEADER = (
    "Internal ID,Date,Reference No.,Name: Internal ID,Created From: Internal ID,Item: Internal ID,Quantity,"
    "Item Rate,Amount,Currency,Status"
)
RECEIPT_HEADER = "Internal ID,Date,Created From: Internal ID,Name: Internal ID,Item: Internal ID,Quantity"


@pytest.fixture()
def built():
    stacks = []

    def build(kit: NetSuiteKit | None = None, **options: object):
        kit = kit or NetSuiteKit()
        stack = make_stack(None, erp_factory=lambda db: kit.make_erp(db, **options))
        stacks.append(stack)
        return kit, stack

    yield build
    for stack in stacks:
        close_stack(stack)


def _write(folder: Path, name: str, *lines: str) -> Path:
    path = folder / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _level0_code(action) -> str:
    with pytest.raises(Level0Error) as refusal:
        action()
    return refusal.value.code


# -- numbers and declarations ----------------------------------------------------------------------------------


def test_a_number_with_more_digits_than_decimal_holds_is_refused_not_rounded() -> None:
    with pytest.raises(MoneyError, match="AMOUNT_PRECISION_EXCEEDED"):
        to_minor("1.00000000000000000000000000001", "USD")  # 28-digit arithmetic would have rounded it away
    with pytest.raises(MoneyError, match="NUMBER_UNREADABLE"):
        to_minor("1." + "1" * 120, "USD")
    assert to_minor(5, "USD") == 500


@pytest.mark.parametrize("tolerance", [-1, True, 1.5])
def test_a_parity_tolerance_is_a_whole_number_of_minor_units(tolerance: object) -> None:
    with pytest.raises(ValueError, match="net_tolerance_minor"):
        ParityPolicy(net_tolerance_minor=tolerance)


def test_level0_options_name_what_they_cannot_take() -> None:
    assert _level0_code(lambda: Level0Options(date_format="MDY", vendor_column_holds="email")) == "VENDOR_KEYING_UNKNOWN"
    assert _level0_code(lambda: Level0Options(date_format="MDY", column_overrides={"bills": {}})) == "UNKNOWN_SOURCE_KIND"


# -- Level 0 rows and assertions -------------------------------------------------------------------------------


def test_rows_that_cannot_be_read_exactly_are_kept_as_rejections(tmp_path: Path) -> None:
    pos = _write(
        tmp_path,
        "po_lines.csv",
        PO_HEADER,
        "1,PO-1,11/02/2026,501,901,-1,10.00,10.00,USD",
        "2,PO-2,11/02/2026,501,901,1,10.00,10.00,XYZ",
        "3,PO-3,11/02/2026,501,901,1",
    )
    conn = open_canonical(":memory:")
    try:
        NetSuiteSavedSearchNormalizer(US).normalize(Level0Sources(po_lines=pos), conn)
        rows = conn.execute("SELECT source_row, column_name, code FROM l0_rejections ORDER BY id").fetchall()
        assert rows == [
            (2, "qty_e4", "NOT_POSITIVE"),
            (3, "currency", "CURRENCY_UNKNOWN"),
            (3, "amount_minor", "AMOUNT_WITHOUT_CURRENCY"),
            (4, "*", "ROW_SHAPE"),
        ]
        assert conn.execute("SELECT COUNT(*) FROM l0_po_lines").fetchone() == (0,)
    finally:
        conn.close()


@pytest.mark.parametrize("body", ["{broken", '{"not": "a list"}'])
def test_a_json_export_that_is_not_a_list_of_records_is_refused(tmp_path: Path, body: str) -> None:
    bills = _write(tmp_path, "bills.json", body)
    conn = open_canonical(":memory:")
    try:
        assert _level0_code(
            lambda: NetSuiteSavedSearchNormalizer(US).normalize(Level0Sources(bill_lines=bills), conn)
        ) == "SOURCE_UNREADABLE"
    finally:
        conn.close()


def test_the_assertions_reach_every_kind_of_mismatch(tmp_path: Path) -> None:
    sources = Level0Sources(
        po_lines=_write(
            tmp_path,
            "po_lines.csv",
            PO_HEADER,
            "1,PO-1,11/02/2026,501,901,10,0.00,0.00,USD",
            "2,PO-2,11/02/2026,501,901,10,10.00,100.00,EUR",
        ),
        receipt_lines=_write(
            tmp_path,
            "receipt_lines.csv",
            RECEIPT_HEADER,
            "21,10/01/2026,1,501,901,1",
            "22,11/03/2026,1,501,902,1",
        ),
        bill_lines=_write(
            tmp_path,
            "bill_lines.csv",
            BILL_HEADER,
            "31,11/05/2026,B-1,501,1,901,1,1.00,1.00,USD,Open",
            "32,11/05/2026,B-2,501,1,902,1,1.00,1.00,USD,Open",
            "33,11/05/2026,B-3,501,9,901,1,1.00,1.00,USD,Open",
        ),
    )
    conn = open_canonical(":memory:")
    try:
        NetSuiteSavedSearchNormalizer(US).normalize(sources, conn)
        results = run_p2p_assertions(conn, in_scope_from="2026-11-01", split_threshold_minor={"USD": 1_000})
        reasons = {name: [(ref, reason) for ref, reason, _ in result.rows] for name, result in results.items()}
        assert reasons["P2P_3_PRICE_OVER_TOLERANCE"] == [
            ("bill:31 line:1", "PRICE_OVER_TOLERANCE"),  # the PO priced it at zero
            ("bill:32 line:1", "SKU_NOT_ON_PO"),
            ("bill:33 line:1", "PO_NOT_FOUND"),
        ]
        assert reasons["P2P_4_SPLIT_ORDERS"] == [("po:2", "NO_THRESHOLD_FOR_CURRENCY")]
        assert reasons["P2P_5_RECEIPT_WITHOUT_BACKING"] == [("receipt:22 line:1", "SKU_NOT_ON_PO")]
    finally:
        conn.close()


# -- the NetSuite connector's edges ----------------------------------------------------------------------------


def test_a_connector_refuses_a_landing_it_cannot_do() -> None:
    class _CannotStage(NetSuiteConnector):
        TEMPLATE = dataclasses.replace(
            NETSUITE_CAPABILITIES,
            supports_bill_staging=False,
            known_gaps=(*NETSUITE_CAPABILITIES.known_gaps, "NO_BILL_STAGING: bills post as they are written"),
        )

    kit = NetSuiteKit()
    with pytest.raises(ValueError, match="landing must be"):
        NetSuiteConnector(transport=kit.transport, state=":memory:", master=MASTER, min_recovery_age_seconds=60, landing="x")
    with pytest.raises(ValueError, match="cannot stage a bill"):
        _CannotStage(transport=kit.transport, state=":memory:", master=MASTER, min_recovery_age_seconds=60)


def test_a_currency_the_master_data_does_not_map_is_not_written(built) -> None:
    kit, s = built(master=MasterData(vendors=dict(MASTER.vendors), items=dict(MASTER.items), currencies={"AUD": "3"}))
    assert code(lambda: s["wb"].execute(draft(s, "PO-E1"), now_utc=T0)) == "MASTER_DATA_UNMAPPED"
    assert kit.transport.writes() == []


def test_a_write_refused_for_its_credentials_is_definite(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-E2")
    kit.server.reject_auth_writes = 1
    assert code(lambda: s["wb"].execute(command, now_utc=t_sign)) == "ERP_AUTH_REJECTED"


def test_an_answer_that_is_not_json_is_a_failed_read(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-E3")
    kit.server.garble_next_read = True
    with pytest.raises(LedgerReadError, match="unreadable answer"):
        s["erp"].find_by_origin(command.erp_external_ref)


def test_a_refusal_that_cannot_be_rechecked_keeps_the_item_in_flight(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-E4")
    kit.server.plain_text_refusal = True  # a 400 whose body is not NetSuite's error JSON
    kit.transport.fail_the_read_after_the_next_write()
    with pytest.raises(LedgerOutcomeUnknown, match="could not be checked"):
        s["wb"].execute(command, now_utc=t_sign)  # a 4xx may mean "already there": nothing is given back
    assert books(s, command) == ("PENDING_POST", "APPLYING")


def test_an_id_the_erp_answers_that_cannot_go_into_a_path_is_refused(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-EB")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    record = kit.server.records["vendorBill"].pop(outcome.external_id)
    kit.server.records["vendorBill"]["1/../9"] = {**record, "id": "1/../9", "externalId": "HAND-9"}
    with pytest.raises(LedgerReadError, match="cannot go into a path") as refusal:
        s["erp"].posted_bill_documents()
    assert refusal.value.code == "ERP_ID_UNSAFE"


def test_a_create_that_cannot_read_the_ledger_first_for_another_reason_says_so(built) -> None:
    kit, s = built()
    command, _ = approved_bill(s, "PO-EC")
    kit.transport.fail_next_read()  # 503 on the look before the write
    assert code(lambda: s["erp"].create_document(command, fencing_token=1)) == "ERP_UNREADABLE"


def test_a_document_found_under_one_origin_but_bound_to_another_is_not_given_away(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-ED")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    stranger = "NARVI:bill-00000000000000ff"
    kit.server.records["vendorBill"][outcome.external_id]["externalId"] = encode_origin(stranger)
    with pytest.raises(LedgerReadError) as refusal:
        s["erp"].find_by_origin(stranger)
    assert refusal.value.code == "ORIGIN_KEY_HELD_BY_ANOTHER"
    assert s["erp"].state.alerts()[-1][0] == "ORIGIN_KEY_HELD_BY_ANOTHER"


def test_a_bill_that_cannot_be_read_back_is_flagged_not_failed(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-E5")
    kit.transport.fail_the_read_after_the_next_write()
    outcome = s["wb"].execute(command, now_utc=t_sign)
    assert [alert[:2] for alert in s["erp"].state.alerts()] == [("READ_BACK_FAILED", outcome.external_id)]


def test_a_create_answered_without_location_is_found_by_its_external_id(built) -> None:
    kit, s = built(NetSuiteKit())
    kit.server.omit_location = True
    command, t_sign = approved_bill(s, "PO-E6")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    assert outcome.external_id in kit.server.records["vendorBill"]


def test_unlinking_what_this_connector_did_not_write_or_a_bill_is_refused(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-E7")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    assert code(lambda: s["erp"].unlink_draft("4242")) == "UNKNOWN_EXTERNAL_ID"
    assert code(lambda: s["erp"].unlink_draft(outcome.external_id)) == "CANNOT_UNLINK_POSTED"


def test_a_draft_reads_as_a_draft_and_a_bill_without_po_as_unlinked(built) -> None:
    kit, s = built()
    command = draft(s, "PO-E8")
    s["wb"].execute(command, now_utc=T0)
    document = s["erp"].find_by_origin(command.erp_external_ref)
    assert (document["status"], document["po_number"], document["amount_minor"]) == ("DRAFT", "PO-E8", 10_000)
    loose = kit.server.bill_without_po(2_000)
    assert {d["external_id"]: d["po_number"] for d in s["erp"].posted_bill_documents()} == {loose: UNLINKED_PO}


def test_a_bill_whose_amounts_cannot_be_read_stops_the_listing(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-E9")
    outcome = s["wb"].execute(command, now_utc=t_sign)
    del kit.server.records["vendorBill"][outcome.external_id]["total"]
    with pytest.raises(LedgerReadError, match="amounts unreadable"):
        s["erp"].posted_bill_documents()


def test_a_second_document_landing_during_a_create_is_refused_and_flagged(built, monkeypatch) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-EA")
    erp = s["erp"]
    real_send = erp._send_create

    def racing(cmd):  # another worker binds the origin while this request is out
        erp.state.bind(cmd.erp_external_ref, "999", cmd.operation.value, "CREATED")
        return real_send(cmd)

    monkeypatch.setattr(erp, "_send_create", racing)
    assert code(lambda: erp.create_document(command, fencing_token=1)) == "ORIGIN_ALREADY_EXISTS"
    assert erp.state.alerts()[0][:1] == ("SECOND_DOCUMENT_FOR_ORIGIN",)
    assert erp.state.binding(command.erp_external_ref).external_id == "999"  # the first binding stands
    assert t_sign > T0
