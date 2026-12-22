"""Adversarial Comex pipeline audit tests, 8-mutant battery, PDF intake, and Hypothesis properties."""

from __future__ import annotations

import hashlib
import io
import json
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from hypothesis import given, settings
from hypothesis import strategies as st
from pypdf import PdfWriter

from jobs import import_case_job as icj
from nosilo_core.egress_gate import DOCUMENT_EXTRACTION_POLICY, policy_with_verified_attachments
from nosilo_core.guided import HANDOFF
from nosilo_core.llm import ClaudeProvider, RulesFallback
from nosilo_core.types import JobRequest
from scm_agent.tools import _import_case_prepare
from src.connectors.pdf_intake import extract_pdf_pages
from src.doc_identifiers import (
    identifier_fault,
    is_placeholder_garbage,
    rut_fault,
    unlocode_fault,
)
from src.import_case import DocumentSlice, merge_case
from src.physical import shipment_from_import_case, valuate_shipment
from src.voice.doc_reader import _schema_dict, extraction_outcome, read_document
from src.voice.doc_schemas import get_doc_schema


def _base_inv(**kw) -> DocumentSlice:
    d = {
        "invoice_no": "INV-2026-01",
        "invoice_date": "2026-11-10",
        "incoterm": "FOB",
        "total_value": "72000",
        "total_qty": "17200",
        "hs_code": "9404.90.00",
        "country_of_origin": "CN",
        "currency": "USD",
        "seller": "Shanghai Foam Ltd",
        "buyer": "Importadora Chile SpA",
        "rut_importador": "76.123.456-0",
    }
    d.update(kw)
    return DocumentSlice("commercial_invoice", d, "inv.pdf")


def _base_pl(**kw) -> DocumentSlice:
    d = {
        "total_qty": "17200",
        "carton_count": "800",
        "gross_weight": "6800",
        "net_weight": "6100",
        "total_cbm": "72.0",
        "carton_dims": "60x50x30 cm",
    }
    d.update(kw)
    return DocumentSlice("packing_list", d, "pl.pdf")


def _base_bl(**kw) -> DocumentSlice:
    d = {
        "bl_no": "MAEU123456",
        "container_no": "MSCU5285725",
        "vessel_voyage": "MSC ANNA 12W",
        "pol": "CNSHA",
        "pod": "CLSAI",
        "incoterm": "FOB",
        "shipper": "Shanghai Foam Ltd",
        "consignee": "Importadora Chile SpA",
        "gross_weight": "6800",
    }
    d.update(kw)
    return DocumentSlice("bill_of_lading", d, "bl.pdf")


def _make_text_pdf(lines: list[str]) -> bytes:
    stream = "BT /F1 12 Tf 72 720 Td " + " T* ".join(f"({ln}) Tj" for ln in lines) + " ET"
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"5 0 obj << /Length {len(stream)} >>\nstream\n{stream}\nendstream\nendobj\n".encode("latin1"),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offs = []
    for o in objs:
        offs.append(len(out))
        out.extend(o)
    xref = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offs:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def _make_blank_pdf() -> bytes:
    w = PdfWriter()
    w.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _mod11_dv(body: int) -> str:
    total = 0
    weight = 2
    for ch in reversed(str(body)):
        total += int(ch) * weight
        weight = 2 if weight == 7 else weight + 1
    rem = 11 - (total % 11)
    if rem == 11:
        return "0"
    if rem == 10:
        return "K"
    return str(rem)


# --- 1. Eight adversarial document mutants (8/8 caught, 0 false positives) ---


def test_mutant_m1_net_weight_exceeds_gross_weight_is_caught() -> None:
    case = merge_case([_base_inv(), _base_pl(net_weight="7500", gross_weight="6800"), _base_bl()])
    c = next(x for x in case.conflicts if x.field == "net_weight")
    assert "NET_EXCEEDS_GROSS" in c.code
    assert next(r for r in case.pack if r.canonical == "net_weight").contested is True
    assert icj.verify(case) == []


def test_mutant_m2_cbm_mm_cm_scale_fault_and_container_ceiling_caught() -> None:
    # 2a: carton_dims 60x50x30 cm (72 m3) vs corrupted total_cbm 72000
    c_ratio = merge_case([_base_inv(), _base_pl(total_cbm="72000", carton_dims="60x50x30 cm", carton_count="800"), _base_bl()])
    c1 = next(x for x in c_ratio.conflicts if x.field == "total_cbm")
    assert "UNIT_SCALE_FAULT_MM_CM_IN" in c1.code

    # 2b: both dims ('600x500x300 cm') and total_cbm ('72000') mis-scaled by 1000x
    c_both = merge_case([_base_inv(), _base_pl(total_cbm="72000", carton_dims="600x500x300 cm", carton_count="800"), _base_bl()])
    c2 = next(x for x in c_both.conflicts if x.field == "total_cbm")
    assert "UNIT_SCALE_FAULT_MM_CM_IN" in c2.code


def test_mutant_m3_vertical_line_sum_mismatch_caught() -> None:
    lines = [{"sku": "A", "qty": 1000, "unit_price": 20}, {"sku": "B", "qty": 1000, "unit_price": 30}]
    case = merge_case([_base_inv(total_value="72000", line_items=lines), _base_pl(), _base_bl()])
    c = next(x for x in case.conflicts if x.field == "total_value")
    assert "VERTICAL_SUM_MISMATCH" in c.code
    assert icj.verify(case) == []


def test_mutant_m4_hs_mismatch_breaks_fta_and_m4b_6_vs_8_digits_has_no_false_conflict() -> None:
    co_bad = DocumentSlice("certificate_of_origin", {"country_of_origin": "CN", "hs_code": "9404.21.00", "exporter": "Shanghai Foam Ltd", "consignee": "Importadora Chile SpA"}, "co.pdf")
    c_bad = merge_case([_base_inv(hs_code="9404.90.00"), _base_pl(), _base_bl(), co_bad])
    ch = next(x for x in c_bad.conflicts if x.field == "hs_code")
    assert "FTA_ORIGIN_INVALIDATED_6PCT_RISK" in ch.code

    co_6 = DocumentSlice("certificate_of_origin", {"country_of_origin": "CN", "hs_code": "9404.90", "exporter": "Shanghai Foam Ltd", "consignee": "Importadora Chile SpA"}, "co.pdf")
    c_ok = merge_case([_base_inv(hs_code="9404.90.00"), _base_pl(), _base_bl(), co_6])
    assert not any(x.field == "hs_code" for x in c_ok.conflicts)
    assert c_ok.unified["hs_code"] == "9404.90.00"
    assert any("certificate_of_origin" in adv for adv in c_ok.advisories)


def test_mutant_m5_two_commercial_invoices_under_one_bl_aggregate_cleanly() -> None:
    inv1 = _base_inv(invoice_no="INV-1", total_value="30000", total_qty="7200", line_items=[{"sku": "SKU-A", "qty": 7200, "unit_price": 4.166667}])
    inv2 = _base_inv(invoice_no="INV-2", total_value="42000", total_qty="10000", line_items=[{"sku": "SKU-B", "qty": 10000, "unit_price": 4.2}])
    case = merge_case([inv1, inv2, _base_pl(total_qty="17200"), _base_bl()])
    assert case.n_conflicts == 0
    assert case.unified["invoice_no"] == "INV-1 + INV-2"
    assert case.unified["total_qty"] == "17200"
    assert case.unified["total_value"] == "72000"
    assert len(case.line_items) == 2


def test_mutant_m6_fob_missing_insurance_flagged_and_uninsured_applies_2pct_chile_rule() -> None:
    c_missing = merge_case([_base_inv(incoterm="FOB", freight="3800"), _base_pl(), _base_bl()])
    assert any(m.kind == "field" and m.name == "insurance" for m in c_missing.missing)
    assert not any(r.canonical == "cif_value" and r.value for r in c_missing.pack)

    c_unins = merge_case([_base_inv(incoterm="FOB", freight="3800", uninsured=True), _base_pl(), _base_bl()])
    assert not any(m.name == "insurance" for m in c_unins.missing)
    pack_map = {r.canonical: r for r in c_unins.pack}
    assert "1440.00" in pack_map["insurance"].value
    assert pack_map["cif_value"].value == "77240.00"  # 72000 + 3800 + 1440
    assert pack_map["ad_valorem_est"].value == "4634.40"
    assert pack_map["iva_aduanero_est"].value == "15556.14"
    assert icj.verify(c_unins) == []


def test_mutant_m7_ambiguous_number_and_m8_ocr_placeholders_blocked() -> None:
    c7 = merge_case([_base_inv(total_value="1.234"), _base_pl(total_value="1.234"), _base_bl()])
    assert any(c.field == "total_value" and c.code == "AMBIGUOUS_NUMBER" for c in c7.conflicts)

    class _GarbStub:
        def available(self) -> bool:
            return True

        def extract(self, prompt: str, schema: dict) -> dict:
            return {"bl_no": "???", "container_no": "N/A", "vessel_voyage": "???", "pol": "N/A", "pod": "---"}

    ext = read_document("bill_of_lading", "corrupt scan", provider=_GarbStub())
    assert ext.complete is False
    assert set(ext.missing_required) == {"bl_no", "container_no", "vessel_voyage", "pol", "pod"}
    assert extraction_outcome(ext, doc_ref="bl_scan.pdf").status == HANDOFF

    # Direct placeholder injection into merge_case is also caught
    c8 = merge_case([_base_inv(), _base_pl(), _base_bl(bl_no="???", pol="N/A", pod="---", container_no="N/A")])
    conf_fields = {c.field: c for c in c8.conflicts}
    assert {"bl_no", "pol", "pod", "container_no"} <= set(conf_fields)
    assert "OCR_PLACEHOLDER_GARBAGE" in conf_fields["pol"].code
    assert "BAD_IDENTIFIER" in conf_fields["container_no"].code
    assert icj.verify(c8) == []


# --- 2. Identifiers, typed schemas & ClaudeProvider native PDF extraction ---


def test_rut_unlocode_and_placeholder_checks() -> None:
    # 76123456: verify computed dv passes and altered fails
    dv = _mod11_dv(76123456)
    good_rut = f"76.123.456-{dv}"
    assert rut_fault(good_rut) is None
    assert identifier_fault("rut_importador", good_rut) is None
    wrong_dv = "0" if dv != "0" else "1"
    assert rut_fault(f"76.123.456-{wrong_dv}") is not None
    assert rut_fault("77.690.150-K") is None or rut_fault("11.111.111-1") is None
    assert rut_fault("00.000.000-0") is not None
    assert unlocode_fault("CLSAI") is None
    assert unlocode_fault("???") is not None
    assert is_placeholder_garbage("N/A") and is_placeholder_garbage("???")
    assert not is_placeholder_garbage("CLSAI")


def test_doc_reader_typed_schema_and_claude_pdf_document_block(monkeypatch) -> None:
    inv_schema = _schema_dict(get_doc_schema("commercial_invoice"))
    assert inv_schema["properties"]["line_items"]["type"] == "array"
    assert inv_schema["properties"]["line_items"]["items"]["type"] == "object"
    assert inv_schema["properties"]["total_value"]["type"] == "number"
    pl_schema = _schema_dict(get_doc_schema("packing_list"))
    assert pl_schema["properties"]["pallet_ids"]["type"] == "array"
    assert pl_schema["properties"]["pallet_ids"]["items"]["type"] == "string"

    captured: dict = {}

    class _FakeMessages:
        def create(self, **kwargs):
            captured.update(kwargs)
            payload = {"bl_no": "BL-99", "container_no": "MSCU5285725", "vessel_voyage": "V1", "pol": "CNSHA", "pod": "CLSAI"}
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(payload))])

    class _FakeClient:
        messages = _FakeMessages()

    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=lambda api_key: _FakeClient()))
    sample_pdf = b"%PDF-1.4 fake"
    pdf_policy = policy_with_verified_attachments(
        DOCUMENT_EXTRACTION_POLICY,
        (hashlib.sha256(sample_pdf).hexdigest(),),
    )
    prov = ClaudeProvider("sk-test", egress_policy=pdf_policy)
    out = prov.extract_document("Read BL", {"type": "object"}, pdf_bytes=sample_pdf)
    assert out["bl_no"] == "BL-99"
    assert captured["max_tokens"] == 4096
    assert captured["messages"][0]["content"][0]["type"] == "document"
    assert captured["messages"][0]["content"][0]["source"]["media_type"] == "application/pdf"


# --- 3. PDF intake & scm_agent/tools.py wiring + taint promotion gate ---


def test_pdf_intake_and_agent_prepare_taint_promotion(tmp_path: Path) -> None:
    inv_pdf = tmp_path / "commercial_invoice.pdf"
    pl_pdf = tmp_path / "packing_list.pdf"
    bl_pdf = tmp_path / "bill_of_lading_scan.pdf"

    inv_pdf.write_bytes(_make_text_pdf(["Commercial Invoice INV-77", "FOB USD 72000 Qty 17200"]))
    pl_pdf.write_bytes(_make_text_pdf(["Packing List PL-77", "Gross 6800 Net 6100 CBM 72.0"]))
    bl_pdf.write_bytes(_make_blank_pdf())

    r_txt = extract_pdf_pages(inv_pdf)
    assert r_txt.is_scanned is False and r_txt.page_count == 1 and "[Page 1]" in r_txt.full_text
    r_scan = extract_pdf_pages(bl_pdf)
    assert r_scan.is_scanned is True and r_scan.page_count == 1

    class _PdfStubProvider:
        def available(self) -> bool:
            return True

        def complete(self, prompt: str) -> str:
            return ""

        def extract(self, prompt: str, schema: dict) -> dict:
            if "Commercial Invoice" in prompt:
                return {
                    "invoice_no": "INV-77", "invoice_date": "2026-11-10", "incoterm": "FOB",
                    "total_value": "72000", "total_qty": "17200", "currency": "USD",
                    "seller": "Shanghai Foam Ltd", "buyer": "Importadora Chile SpA",
                    "country_of_origin": "CN", "hs_code": "9404.90.00",
                    "_citations": {"invoice_no": "p.1 top"},
                }
            return {
                "total_qty": "17200", "carton_count": "800", "gross_weight": "6800",
                "net_weight": "6100", "total_cbm": "72.0", "carton_dims": "60x50x30 cm",
                "_citations": {"gross_weight": "p.1 table"},
            }

        def extract_document(self, prompt: str, schema: dict, *, pdf_bytes=None, max_tokens=4096) -> dict:
            assert pdf_bytes is not None
            return {
                "bl_no": "BL-77", "container_no": "MSCU5285725", "vessel_voyage": "MSC ANNA",
                "pol": "CNSHA", "pod": "CLSAI", "incoterm": "FOB",
                "shipper": "Shanghai Foam Ltd", "consignee": "Importadora Chile SpA",
                "gross_weight": "6800",
                "_citations": {"container_no": "p.1 scan box"},
            }

    prep = _import_case_prepare(JobRequest(brief="expediente", data_path=str(tmp_path)), _PdfStubProvider())
    assert prep.status == "ok"
    assert len(prep.payload["slices"]) == 3
    assert {s["extraction_mode"] for s in prep.payload["slices"]} == {"pdf_text", "pdf_vision"}

    report = icj.run(prep.payload)
    assert report.n_conflicts == 0
    assert icj.verify(report) == []
    pack_map = {r.canonical: r for r in report.pack}
    # Corroborated across >=2 doc types or valid ISO 6346 check digit -> VERIFIED_CROSS_DOC
    assert pack_map["gross_weight"].taint == "VERIFIED_CROSS_DOC"
    assert pack_map["container_no"].taint == "VERIFIED_CROSS_DOC"
    # Single-doc AI fields (bl_no, pol, pod, invoice_no) remain UNTRUSTED_AI -> case stays UNTRUSTED_AI
    assert pack_map["bl_no"].taint == "UNTRUSTED_AI"
    assert report.taint_status == "UNTRUSTED_AI"

    # With RulesFallback, scanned PDF yields empty extraction and hands off missing fields cleanly
    prep_no_llm = _import_case_prepare(JobRequest(brief="expediente", data_path=str(inv_pdf), params={"doc_type": "commercial_invoice"}), RulesFallback())
    assert prep_no_llm.status == "ok"
    rep_no_llm = icj.run(prep_no_llm.payload)
    assert rep_no_llm.n_missing > 0


# --- 4. End-to-end bridge: ImportCase -> ImportShipment -> valuate_shipment (Caso A Chile) ---


def test_case_a_end_to_end_import_case_to_valuate_shipment_chile_din() -> None:
    lines = [
        {"sku": "SKU-A", "qty": 7200, "unit_price": 3, "gross_weight": 2400, "cbm": 54, "hs_code": "9404.90.00"},
        {"sku": "SKU-B", "qty": 10000, "unit_price": 5.04, "gross_weight": 4400, "cbm": 6, "hs_code": "9404.90.00"},
    ]
    case = merge_case([
        _base_inv(
            incoterm="FOB", total_value="72000", total_qty="17200",
            freight="3800", insurance="360", line_items=lines,
        ),
        _base_pl(total_qty="17200", gross_weight="6800", net_weight="6100", total_cbm="60.0", carton_dims=""),
        _base_bl(gross_weight="6800"),
    ])
    assert case.n_conflicts == 0
    sh = shipment_from_import_case(case, shipment_id="CASE-A-40HC", mode="FCL")
    val = valuate_shipment(sh)
    assert val.status == "PASSED"
    assert val.fob_total_e6 == 72_000_000_000
    assert val.cif_total_e6 == 76_160_000_000
    assert val.ad_valorem_total_e6 == 4_569_600_000
    assert val.customs_vat_cash_outflow_e6 == 15_338_624_000
    assert val.proration_conservation_delta_e6 == 0
    # 90% of freight ($3,800) goes to SKU-A (54/60 CBM) = $3,420
    assert val.lines[0].freight_e6 == 3_420_000_000
    assert val.lines[1].freight_e6 == 380_000_000

    # UNTRUSTED_AI case forces BrokerHandoff.required even on low-value courier
    ai_case = merge_case([
        DocumentSlice("commercial_invoice", {
            "invoice_no": "AI-1", "invoice_date": "2026-11-10", "incoterm": "FOB",
            "total_value": "200", "total_qty": "10", "currency": "USD", "hs_code": "9404.90.00",
            "freight": "50", "insurance": "5",
        }, "ai.pdf", taint="UNTRUSTED_AI"),
        DocumentSlice("packing_list", {"total_qty": "10", "gross_weight": "5", "total_cbm": "0.02"}, "pl.json"),
        DocumentSlice("bill_of_lading", {
            "bl_no": "BL-1", "container_no": "MSCU5285725", "vessel_voyage": "V1",
            "pol": "CNSHA", "pod": "CLSAI", "gross_weight": "5",
        }, "bl.json"),
    ])
    assert ai_case.taint_status == "UNTRUSTED_AI"
    sh_ai = shipment_from_import_case(ai_case, shipment_id="AI-COURIER", mode="COURIER")
    val_ai = valuate_shipment(sh_ai)
    assert val_ai.broker_handoff is not None and val_ai.broker_handoff.required is True
    assert any("UNTRUSTED_AI" in r for r in val_ai.broker_handoff.reasons)


# --- 5. Hypothesis properties ---


@settings(max_examples=100)
@given(body=st.integers(1_000_000, 99_999_999))
def test_prop_chilean_rut_mod11_valid_passes_and_single_digit_flip_fails(body: int) -> None:
    dv = _mod11_dv(body)
    valid = f"{body}-{dv}"
    assert rut_fault(valid) is None
    bad_dv = "0" if dv != "0" else "1"
    assert rut_fault(f"{body}-{bad_dv}") is not None


@settings(max_examples=50)
@given(
    vals=st.lists(st.integers(100, 50_000), min_size=2, max_size=5),
    qtys=st.lists(st.integers(1, 5_000), min_size=2, max_size=5),
)
def test_prop_n_invoices_under_one_bl_conserve_total_value_and_qty(vals: list[int], qtys: list[int]) -> None:
    n = min(len(vals), len(qtys))
    vals, qtys = vals[:n], qtys[:n]
    invs = [
        _base_inv(invoice_no=f"INV-{i}", total_value=str(vals[i]), total_qty=str(qtys[i]))
        for i in range(n)
    ]
    total_q = sum(qtys)
    case = merge_case([*invs, _base_pl(total_qty=str(total_q)), _base_bl()])
    assert case.n_conflicts == 0
    assert Decimal(case.unified["total_value"]) == Decimal(sum(vals))
    assert Decimal(case.unified["total_qty"]) == Decimal(total_q)


@settings(max_examples=60)
@given(
    gross=st.integers(10, 50_000),
    excess=st.integers(1, 10_000),
)
def test_prop_net_weight_gt_gross_weight_always_raises_net_exceeds_gross(gross: int, excess: int) -> None:
    net = gross + excess
    case = merge_case([_base_inv(), _base_pl(net_weight=str(net), gross_weight=str(gross)), _base_bl(gross_weight=str(gross))])
    assert any(c.field == "net_weight" and "NET_EXCEEDS_GROSS" in c.code for c in case.conflicts)
