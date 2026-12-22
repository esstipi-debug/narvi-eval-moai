"""The pieces every connector shares: exact numbers, the origin encoding, the notebook, retries, master data, httpx."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from erp_control_seam.adapters.live.base import MasterData, RetryPolicy
from erp_control_seam.adapters.live.jsonwire import JsonWireError, dumps_exact, loads_exact
from erp_control_seam.adapters.live.origin import decode_origin, encode_origin, kind_of_origin
from erp_control_seam.adapters.live.state import ConnectorState, Intent
from erp_control_seam.adapters.live.transport import HttpRequest, HttpResponse, TransportError
from erp_control_seam.adapters.money import (
    MoneyError,
    currency_exponent,
    from_minor,
    parse_decimal_text,
    price_e6,
    quantity_e4,
    to_minor,
)
from erp_control_seam.adapters.port import WritebackExecutionError
from erp_control_seam.wire import LedgerOperation

FIXED = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)


def _money_code(action) -> str:
    with pytest.raises(MoneyError) as refusal:
        action()
    return refusal.value.code


# -- numbers ----------------------------------------------------------------------------------------------------


def test_json_numbers_stay_exact_both_ways() -> None:
    body = loads_exact('{"total": 115.10, "lines": [{"qty": 3, "rate": 0.1}], "ok": true, "none": null}')
    assert body == {"total": Decimal("115.10"), "lines": [{"qty": 3, "rate": Decimal("0.1")}], "ok": True, "none": None}
    assert dumps_exact({"total": Decimal("115.10"), "qty": 3, "id": "a\"b"}) == '{"total":115.10,"qty":3,"id":"a\\"b"}'


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        (lambda: loads_exact('{"x": NaN}'), "JSON_NON_FINITE"),
        (lambda: loads_exact("{not json"), "JSON_UNREADABLE"),
        (lambda: dumps_exact({"x": 0.1}), "JSON_FLOAT_REFUSED"),
        (lambda: dumps_exact({"x": Decimal("Infinity")}), "JSON_NON_FINITE"),
        (lambda: dumps_exact({1: "x"}), "JSON_KEY_NOT_TEXT"),
        (lambda: dumps_exact({"x": object()}), "JSON_TYPE_REFUSED"),
    ],
)
def test_json_refuses_what_cannot_be_exact(action, expected: str) -> None:
    with pytest.raises(JsonWireError) as refusal:
        action()
    assert refusal.value.code == expected


def test_money_is_taken_exactly_or_refused_with_a_reason() -> None:
    assert (to_minor("1,234.56", "USD"), to_minor(Decimal("1500"), "JPY"), to_minor("1.234", "KWD")) == (
        123456,
        1500,
        1234,
    )
    assert (quantity_e4("0.5"), price_e6("10.012345"), from_minor(-505, "GBP")) == (5000, 10012345, Decimal("-5.05"))
    assert parse_decimal_text("-12,345.6700") == Decimal("-12345.6700") and currency_exponent(" aud ") == 2


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        (lambda: to_minor("1.005", "USD"), "AMOUNT_PRECISION_EXCEEDED"),
        (lambda: to_minor("1.5", "JPY"), "AMOUNT_PRECISION_EXCEEDED"),
        (lambda: to_minor("10", "XYZ"), "CURRENCY_UNKNOWN"),
        (lambda: to_minor("10", " "), "CURRENCY_MISSING"),
        (lambda: to_minor(1.5, "USD"), "FLOAT_REFUSED"),
        (lambda: to_minor(True, "USD"), "FLOAT_REFUSED"),
        (lambda: to_minor("$10.00", "USD"), "NUMBER_UNREADABLE"),
        (lambda: to_minor("1,23.00", "USD"), "NUMBER_UNREADABLE"),
        (lambda: to_minor("1e3", "USD"), "NUMBER_UNREADABLE"),
        (lambda: to_minor(Decimal("NaN"), "USD"), "NUMBER_NOT_FINITE"),
        (lambda: to_minor(["10"], "USD"), "NUMBER_UNREADABLE"),
        (lambda: quantity_e4("0.00001"), "QUANTITY_PRECISION_EXCEEDED"),
        (lambda: price_e6("0.0000001"), "PRICE_PRECISION_EXCEEDED"),
        (lambda: parse_decimal_text(10), "NUMBER_NOT_TEXT"),
        (lambda: from_minor(1.0, "USD"), "MINOR_NOT_INTEGER"),
        (lambda: to_minor(Decimal("1E+999999999"), "USD"), "NUMBER_OUT_OF_RANGE"),
        (lambda: to_minor("1" + "0" * 18, "USD"), "NUMBER_OUT_OF_RANGE"),
    ],
)
def test_money_refuses_what_it_would_have_to_round_or_guess(action, expected: str) -> None:
    assert _money_code(action) == expected


# -- origins ----------------------------------------------------------------------------------------------------


def test_an_origin_is_written_into_an_erp_key_and_read_back_exactly() -> None:
    assert encode_origin("NARVI:bill-0123abcd") == "NARVI_bill-0123abcd"
    assert decode_origin("NARVI_bill-0123abcd") == "NARVI:bill-0123abcd"
    assert (decode_origin("HAND-1001"), decode_origin(None)) == (None, None)
    assert kind_of_origin("NARVI:dpo-01") == LedgerOperation.CREATE_DRAFT_PO
    for foreign in ("NARVI:other-1", "SAP:bill-1", "NARVI:bill-a b"):
        with pytest.raises(WritebackExecutionError, match="ORIGIN_REF_NOT_ENCODABLE"):
            encode_origin(foreign)
        with pytest.raises(WritebackExecutionError, match="ORIGIN_REF_NOT_ENCODABLE"):
            kind_of_origin(foreign)


# -- the notebook -----------------------------------------------------------------------------------------------


def test_the_notebook_fences_binds_once_and_remembers_what_it_saw(tmp_path) -> None:
    state = ConnectorState(tmp_path / "state.sqlite3", connector="fake", clock=lambda: FIXED)
    try:
        state.admit_writer("NARVI:bill-1", 5)
        state.raise_fence("NARVI:bill-1", 9)
        with pytest.raises(WritebackExecutionError, match="STALE_FENCING_TOKEN"):
            state.admit_writer("NARVI:bill-1", 8)
        state.record_intent(Intent("NARVI:bill-1", "POST_VENDOR_BILL", "V|INV-1", "PO-1"))
        state.record_intent(Intent("NARVI:bill-1", "POST_VENDOR_BILL", "other", "PO-2"))  # the first one stays
        assert state.intent("NARVI:bill-1") == Intent("NARVI:bill-1", "POST_VENDOR_BILL", "V|INV-1", "PO-1")
        assert state.bind("NARVI:bill-1", "77", "POST_VENDOR_BILL", "CREATED").external_id == "77"
        assert state.bind("NARVI:bill-1", "78", "POST_VENDOR_BILL", "CREATED").external_id == "77"  # once
        assert state.bind("NARVI:bill-2", "77", "POST_VENDOR_BILL", "CREATED").origin_ref == "NARVI:bill-1"
        assert (state.tax_baseline("77", 100, 1100), state.tax_baseline("77", 90, 1090)) == (100, 100)
        state.bury("12", "NARVI:dpo-1")
        state.bury("12", "NARVI:dpo-1")
        assert state.buried("12") and not state.buried("13")
        state.link_po("40", "PO-1")
        assert (state.po_number_of("40"), state.erp_po_id_of("PO-1"), state.po_number_of("41")) == ("PO-1", "40", None)
        state.raise_alert("CODE", "77", "detail")
        assert state.alerts() == [("CODE", "77", "detail")]
    finally:
        state.close()
    with pytest.raises(ValueError, match="belongs to the 'fake' connector"):
        ConnectorState(tmp_path / "state.sqlite3", connector="other")
    assert list(tmp_path.glob("*.sqlite3"))[0].unlink() is None  # nothing keeps the file open


# -- retries and master data ------------------------------------------------------------------------------------


def test_a_retry_waits_what_the_erp_says_or_doubles_up_to_a_ceiling() -> None:
    policy = RetryPolicy(base_delay_seconds=1.0, max_delay_seconds=5.0)
    assert [policy.delay(attempt, None) for attempt in (1, 2, 3, 4)] == [1.0, 2.0, 4.0, 5.0]
    assert (policy.delay(1, " 3 "), policy.delay(1, "120"), policy.delay(2, "Wed, 21 Oct 2026 07:28:00 GMT")) == (
        3.0,
        5.0,
        2.0,
    )
    with pytest.raises(ValueError, match="max_attempts"):
        RetryPolicy(max_attempts=0)


def test_master_data_is_one_to_one_and_says_what_is_missing() -> None:
    with pytest.raises(ValueError, match="vendors maps two keys"):
        MasterData(vendors={"A": "1", "B": "1"}, items={})
    master = MasterData(vendors={"A": "1"}, items={"SKU-1": "9"}, currencies={"USD": "2"})
    assert (master.currency("USD"), MasterData(vendors={}, items={}).currency("AUD")) == ("2", "AUD")
    assert (master.reverse(master.vendors, "1"), master.reverse(master.vendors, "2")) == ("A", None)
    with pytest.raises(TypeError):
        master.vendors["B"] = "2"  # the maps cannot be changed after they were checked


# -- httpx ------------------------------------------------------------------------------------------------------


def test_the_httpx_transport_passes_answers_and_sorts_failures_by_whether_they_left() -> None:
    httpx = pytest.importorskip("httpx")
    from erp_control_seam.adapters.live.httpx_transport import HttpxTransport

    def handler(request):
        if request.url.path == "/connect":
            raise httpx.ConnectError("refused", request=request)
        if request.url.path == "/read":
            raise httpx.ReadTimeout("slow", request=request)
        assert request.headers["X-Test"] == "1" and request.url.params["a"] == "b"
        return httpx.Response(201, headers={"Location": "/thing/7"}, content=b'{"id": 7}')

    with httpx.Client(transport=httpx.MockTransport(handler), base_url="https://erp.invalid") as client:
        transport = HttpxTransport(client)
        answer = transport.send(HttpRequest("POST", "/thing", params={"a": "b"}, headers={"X-Test": "1"}, body="{}"))
        assert (answer.status, answer.header("location"), answer.body) == (201, "/thing/7", '{"id": 7}')
        for path, sent in (("/connect", False), ("/read", True)):
            with pytest.raises(TransportError) as failure:
                transport.send(HttpRequest("GET", path))
            assert failure.value.request_sent is sent
    assert HttpResponse(200, {"A": "1"}).header("missing") is None
