"""What the two independent reviews of the connector foundations found (2026-11-19), each pinned by a test.

Code review: a 4xx that cannot be rechecked must keep the reservation; a 2xx whose id cannot be read is
an unknown outcome; an assertion with only unreadable rows must not say CLEAN; a bill item line with no
quantity or price must fail, not pass. Security review: every httpx failure is classified; an id the
ERP answers cannot steer a URL; JSON with repeated keys, huge bodies or deep nesting is refused; an
error code is a plain token; a client file cannot bloat memory, smuggle a formula into a report, or
split one vendor in two with Unicode or spacing.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from erp_control_seam.adapters.level0 import parsing
from erp_control_seam.adapters.level0.canonical import open_canonical
from erp_control_seam.adapters.level0.contract import Level0Error, Level0Options, Level0Sources
from erp_control_seam.adapters.level0.netsuite import NetSuiteSavedSearchNormalizer
from erp_control_seam.adapters.level0.p2p_assertions import run_p2p_assertions
from erp_control_seam.adapters.live.jsonwire import JsonWireError, loads_exact
from erp_control_seam.adapters.live.transport import HttpRequest, HttpResponse, TransportError
from erp_control_seam.adapters.port import LedgerOutcomeUnknown, LedgerReadError

from fakes.netsuite import NetSuiteKit
from ledger_flows import approved_bill, books
from stack import close_stack, make_stack

US = Level0Options(date_format="MDY")
BILL_HEADER = (
    "Internal ID,Date,Reference No.,Name: Internal ID,Created From: Internal ID,Item: Internal ID,Quantity,"
    "Item Rate,Amount,Currency,Status"
)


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


@pytest.fixture()
def conn():
    connection = open_canonical(":memory:")
    try:
        yield connection
    finally:
        connection.close()


def _normalize(conn, tmp_path: Path, name: str, *lines: str, options: Level0Options = US):
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return NetSuiteSavedSearchNormalizer(options).normalize(Level0Sources(bill_lines=path), conn)


def _level0_code(action) -> str:
    with pytest.raises(Level0Error) as refusal:
        action()
    return refusal.value.code


# -- Level 1 ---------------------------------------------------------------------------------------------------


def test_every_httpx_failure_is_classified_and_never_escapes_raw() -> None:
    httpx = pytest.importorskip("httpx")
    from erp_control_seam.adapters.live.httpx_transport import HttpxTransport

    def handler(request):
        raise httpx.TooManyRedirects("loop", request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(handler), base_url="https://erp.invalid") as client,
        pytest.raises(TransportError) as failure,
    ):
        HttpxTransport(client).send(HttpRequest("POST", "/thing", body="{}"))
    assert failure.value.request_sent is True  # it may have reached the ERP: unknown, not refused


class _Redirecting:
    """A transport whose ERP answers every write with a redirect."""

    def __init__(self, inner) -> None:
        self.inner = inner

    def send(self, request: HttpRequest) -> HttpResponse:
        if self.inner.server.is_write(request) and request.path.endswith("!transform/vendorBill"):
            return HttpResponse(302, {"Location": "https://elsewhere.invalid/"})
        return self.inner.send(request)


def test_a_write_answered_with_a_redirect_is_an_unknown_outcome(built) -> None:
    kit = NetSuiteKit()
    kit.transport = _Redirecting(kit.transport)
    kit, s = built(kit)
    command, t_sign = approved_bill(s, "PO-H1")
    with pytest.raises(LedgerOutcomeUnknown):
        s["wb"].execute(command, now_utc=t_sign)
    assert books(s, command) == ("PENDING_POST", "APPLYING")


def test_a_location_on_another_path_is_not_taken_for_the_new_id(built) -> None:
    kit, s = built()
    command, t_sign = approved_bill(s, "PO-H2")
    real = kit.server._create

    def elsewhere(*args, **kwargs):
        real(*args, **kwargs)  # the record is created; only the answer points somewhere else
        return HttpResponse(204, {"Location": "https://evil.invalid/services/rest/record/v1/customer/1"})

    kit.server._create = elsewhere
    outcome = s["wb"].execute(command, now_utc=t_sign)
    assert outcome.external_id in kit.server.records["vendorBill"]  # found by its external id instead


def test_an_error_code_that_is_not_a_plain_token_is_dropped(built) -> None:
    kit, s = built()
    erp = s["erp"]
    noisy = HttpResponse(400, {}, '{"o:errorDetails": [{"o:errorCode": "BAD\\nINJECTED"}]}')
    assert erp._error_code(noisy) == ""
    assert erp._error_code(HttpResponse(400, {}, '{"o:errorDetails": ["not a dict"]}')) == ""
    assert erp._error_code(HttpResponse(400, {}, '{"o:errorDetails": [{"o:errorCode": "USER_ERROR"}]}')) == "USER_ERROR"


@pytest.mark.parametrize(
    "page",
    [
        '{"items": "not a list", "count": 0, "totalResults": 0}',
        '{"items": [], "count": 3, "totalResults": 3}',
        '{"items": [{"id": "1"}, {"id": "1"}], "count": 2, "totalResults": 2}',
        '[1, 2]',
    ],
    ids=["items-not-a-list", "count-lies", "same-bill-twice", "not-an-object"],
)
def test_a_suiteql_page_that_cannot_be_trusted_is_a_failed_read(built, page: str) -> None:
    kit, s = built()
    real = kit.server._suiteql
    kit.server._suiteql = lambda request: HttpResponse(200, {}, page)
    with pytest.raises(LedgerReadError):
        s["erp"].posted_bill_documents()
    kit.server._suiteql = real


def test_paging_that_never_ends_is_cut_off(built, monkeypatch) -> None:
    kit, s = built()
    monkeypatch.setattr("erp_control_seam.adapters.live.netsuite.MAX_PAGES", 3)
    pages = iter(range(10))
    kit.server._suiteql = lambda request: HttpResponse(
        200, {}, f'{{"items": [{{"id": "{next(pages)}"}}], "count": 1, "totalResults": 1000000}}'
    )
    with pytest.raises(LedgerReadError, match="kept paging"):
        s["erp"].posted_bill_documents()


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ('{"a": 1, "a": 2}', "JSON_DUPLICATE_KEY"),
        ("[" * 100_000 + "]" * 100_000, "JSON_UNREADABLE"),
        ("1" * 5_000, "JSON_UNREADABLE"),
    ],
    ids=["repeated-key", "deep-nesting", "huge-integer"],
)
def test_json_that_would_be_guessed_or_blow_up_is_refused(text: str, code: str) -> None:
    with pytest.raises(JsonWireError) as refusal:
        loads_exact(text)
    assert refusal.value.code == code


def test_json_over_the_size_limit_is_refused_before_parsing(monkeypatch) -> None:
    monkeypatch.setattr("erp_control_seam.adapters.live.jsonwire.MAX_JSON_CHARS", 10)
    with pytest.raises(JsonWireError, match="JSON_TOO_LARGE"):
        loads_exact('{"total": 115.10}')


# -- Level 0 ---------------------------------------------------------------------------------------------------


def test_a_document_with_one_unreadable_line_is_rejected_whole(conn, tmp_path: Path) -> None:
    report = _normalize(
        conn,
        tmp_path,
        "bills.csv",
        BILL_HEADER,
        "1,11/05/2026,B-1,501,10,901,1,1.00,1.00,USD,Open",
        "1,11/05/2026,B-1,501,10,902,1,1.00,1.005,USD,Open",
    )
    assert (report.accepted["bill_lines"], report.rejected["bill_lines"]) == (0, 2)
    codes = [code for (code,) in conn.execute("SELECT code FROM l0_rejections ORDER BY id")]
    assert codes == ["AMOUNT_PRECISION_EXCEEDED", "DOCUMENT_PARTLY_UNREADABLE"]


def test_an_assertion_whose_only_rows_are_unreadable_is_not_clean(conn, tmp_path: Path) -> None:
    _normalize(conn, tmp_path, "bills.csv", BILL_HEADER, "1,13/05/2026,B-1,501,10,901,1,1.00,1.00,USD,Open")
    result = run_p2p_assertions(conn, in_scope_from="2026-11-01")["P2P_1_DUPLICATE_VENDOR_INVOICE"]
    assert (result.status, [reason for _, reason, _ in result.rows]) == ("VIOLATIONS", ["UNREADABLE_ROW:DATE_UNREADABLE"])


def test_a_bill_item_line_without_quantity_or_price_fails_instead_of_passing(conn, tmp_path: Path) -> None:
    pos = tmp_path / "pos.csv"
    pos.write_text(
        "Internal ID,Document Number,Date,Name: Internal ID,Item: Internal ID,Quantity,Item Rate,Amount,Currency\n"
        "10,PO-10,11/02/2026,501,901,5,1.00,5.00,USD\n",
        encoding="utf-8",
    )
    receipts = tmp_path / "receipts.csv"
    receipts.write_text(
        "Internal ID,Date,Created From: Internal ID,Name: Internal ID,Item: Internal ID,Quantity\n"
        "20,11/03/2026,10,501,901,5\n",
        encoding="utf-8",
    )
    bills = tmp_path / "bills.csv"
    bills.write_text(BILL_HEADER + "\n1,11/05/2026,B-1,501,10,901,,,1.00,USD,Open\n", encoding="utf-8")
    NetSuiteSavedSearchNormalizer(US).normalize(Level0Sources(po_lines=pos, receipt_lines=receipts, bill_lines=bills), conn)
    results = run_p2p_assertions(conn, in_scope_from="2026-11-01")
    assert [r for _, r, _ in results["P2P_2_BILLED_OVER_RECEIVED"].rows] == ["QUANTITY_MISSING"]
    assert [r for _, r, _ in results["P2P_3_PRICE_OVER_TOLERANCE"].rows] == ["PRICE_MISSING"]


def test_a_header_that_names_a_column_twice_is_refused(conn, tmp_path: Path) -> None:
    header = BILL_HEADER + ",Amount"
    assert _level0_code(lambda: _normalize(conn, tmp_path, "bills.csv", header)) == "DUPLICATE_COLUMN"


def test_only_csv_and_json_are_read_and_size_is_capped(conn, tmp_path: Path, monkeypatch) -> None:
    assert _level0_code(lambda: _normalize(conn, tmp_path, "bills.xml", BILL_HEADER)) == "SOURCE_FORMAT_UNKNOWN"
    monkeypatch.setattr(parsing, "MAX_SOURCE_BYTES", 10)
    assert _level0_code(lambda: _normalize(conn, tmp_path, "bills.csv", BILL_HEADER)) == "SOURCE_TOO_LARGE"


def test_one_vendor_written_two_ways_is_one_vendor(conn, tmp_path: Path) -> None:
    options = Level0Options(
        date_format="DMY",
        vendor_column_holds="name",
        vendor_salt=b"0123456789abcdef-salt",
        column_overrides={"bill_lines": {"vendor_key": "Name"}},
    )
    _normalize(
        conn,
        tmp_path,
        "bills.csv",
        "Internal ID,Date,Reference No.,Name,Amount,Currency",
        "1,19/11/2026,A-1,ＡＣＭＥ  Pty Ltd,10.00,AUD",  # fullwidth letters and a double space
        "2,19/11/2026,A-1,acme pty ltd,10.00,AUD",
        options=options,
    )
    assert len({key for (key,) in conn.execute("SELECT vendor_key FROM l0_bill_lines")}) == 1


def test_a_rejection_never_repeats_a_long_cell_or_a_formula(conn, tmp_path: Path) -> None:
    _normalize(
        conn,
        tmp_path,
        "bills.csv",
        BILL_HEADER,
        f"1,11/05/2026,B-1,501,10,901,1,1.00,{'9' * 400},USD,Open",
        "2,=HYPERLINK(1),B-2,501,10,901,1,1.00,1.00,USD,Open",
    )
    details = [detail for (detail,) in conn.execute("SELECT detail FROM l0_rejections ORDER BY id")]
    assert all(len(detail) <= parsing.MAX_ECHO + 2 for detail in details)
    assert not any(detail.startswith(("=", "+", "-", "@")) for detail in details)


def test_a_json_number_far_from_the_decimal_point_is_an_unreadable_row(conn, tmp_path: Path) -> None:
    bills = tmp_path / "bills.json"
    bills.write_text(
        '[{"Internal ID": 1, "Date": "11/19/2026", "Reference No.": "J-1", "Name: Internal ID": 501, '
        '"Amount": 1E+999999, "Currency": "USD"}]',
        encoding="utf-8",
    )
    report = NetSuiteSavedSearchNormalizer(US).normalize(Level0Sources(bill_lines=bills), conn)
    assert report.rejected["bill_lines"] == 1
    assert conn.execute("SELECT code FROM l0_rejections").fetchone() == ("NUMBER_UNREADABLE",)
    assert Decimal("1E+999999").adjusted() > parsing.MAX_JSON_EXPONENT
