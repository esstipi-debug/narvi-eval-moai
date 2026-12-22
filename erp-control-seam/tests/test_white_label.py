"""Tests for white-label multi-tenant isolation, PDF quarantine, materiality, and workpaper packs."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from openpyxl import load_workbook
from pypdf import PdfWriter
from reportlab.pdfgen import canvas

import erp_control_seam.white_label.pdf_quarantine as pdf_quarantine_mod
import erp_control_seam.white_label.tenant_vault as tenant_vault_mod
from erp_control_seam.adapters.level0.p2p_assertions import CLEAN, NOT_EVALUABLE, VIOLATIONS, AssertionResult
from erp_control_seam.crypto import CryptoError, KeyPair, PublicKeyRegistry, canonical_hash
from erp_control_seam.white_label import (
    DeploymentJurisdiction,
    MaterialityPolicy,
    PartnerBrandProfile,
    PdfQuarantineBoundary,
    PurgeCertificate,
    TenantVault,
    TenantVaultError,
    UseCaseKind,
    WhiteLabelEventError,
    WorkpaperBrandLeakError,
    WorkpaperIntegrityError,
    assert_jurisdiction_allowed,
    build_purge_envelope,
    build_workpaper_envelope,
    export_white_label_workpaper_pack,
    grade_review_session,
    inject_review_canaries,
    main as white_label_cli_main,
    normalize_stream_slug,
    prioritize_findings,
    run_white_label_deal,
    sign_workpaper_manifest,
    verify_white_label_stream,
    verify_workpaper_manifest,
    verify_workpaper_pack,
    write_white_label_events_jsonl,
)
from erp_control_seam.wire import Taint

MASTER_SECRET = b"white-label-master-secret-32-bytes!"
CANARY_SECRET = b"white-label-canary-secret-32-bytes!"
REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_text_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    y = 780
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.showPage()
    c.save()
    return buf.getvalue()


def _make_scanned_pdf() -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.rect(50, 500, 200, 100, stroke=1, fill=0)
    c.showPage()
    c.save()
    return buf.getvalue()


def _make_encrypted_pdf(inner_pdf: bytes) -> bytes:
    writer = PdfWriter(clone_from=io.BytesIO(inner_pdf))
    writer.encrypt("locked-test-pass")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _valid_invoice_pdf(
    *,
    doc_number: str = "INV-9001",
    po_number: str = "1001",
    vendor: str = "Acme Supply Co",
    currency: str = "USD",
    bill_date: str = "11/10/2026",
    sku: str = "Widget A",
    qty: str = "10",
    unit_price_minor: int = 1200,
    line_amount_minor: int = 12000,
    declared_total_minor: int = 12000,
) -> bytes:
    return _make_text_pdf(
        [
            f"DocNumber: {doc_number}",
            f"SupplierTaxId: {vendor}",
            f"PoNumber: {po_number}",
            f"Currency: {currency}",
            f"BillDate: {bill_date}",
            "TaxMinor: 0",
            "ShippingMinor: 0",
            f"DeclaredTotalMinor: {declared_total_minor}",
            f"LINE|{sku}|{qty}|EA|{unit_price_minor}|{line_amount_minor}",
        ]
    )


# ---------------------------------------------------------------------------
# 1. Tenant isolation, revocable keys, jurisdiction guardrail, and purge
# ---------------------------------------------------------------------------


def test_tenant_vault_isolation_revocation_and_id_validation(tmp_path: Path) -> None:
    vault = TenantVault(tmp_path / "vault", MASTER_SECRET)
    for bad_id in ("../escape", "firm.one", "CON", "a", "FirmUpper", "firm/two"):
        with pytest.raises(TenantVaultError) as exc:
            vault.registry.issue_key(bad_id, issued_at_utc="2026-12-01T10:00:00Z")
        assert exc.value.code == "INVALID_TENANT_ID"

    key_a = vault.registry.issue_key("firm_alpha", issued_at_utc="2026-12-01T10:00:00Z")
    key_b = vault.registry.issue_key("firm_beta", issued_at_utc="2026-12-01T10:00:00Z")

    registry_text = (tmp_path / "vault" / "_registry" / "firm_keys.json").read_text(encoding="utf-8")
    assert key_a.api_key not in registry_text
    assert key_a.api_key.rsplit("_", 1)[1] not in registry_text

    deal_a = vault.create_deal(
        "firm_alpha",
        "deal_01",
        api_key=key_a.api_key,
        use_case=UseCaseKind.FINANCIAL_WORKING_CAPITAL_DD,
        deployment_mode=DeploymentJurisdiction.REMOTE_NON_ATTEST_FDD,
        opened_at_utc="2026-12-01T10:01:00Z",
    )
    assert deal_a.canonical_db_path.is_file()

    # Cross-firm key and malformed key fail closed.
    for bad_key in (key_b.api_key, "wl_firm_alpha_deadbeef_invalid", "not-a-key"):
        with pytest.raises(TenantVaultError) as exc:
            vault.load_deal("firm_alpha", "deal_01", api_key=bad_key)
        assert exc.value.code == "FIRM_ACCESS_DENIED"

    # Duplicate deal fails closed.
    with pytest.raises(TenantVaultError) as exc_dup:
        vault.create_deal(
            "firm_alpha",
            "deal_01",
            api_key=key_a.api_key,
            use_case=UseCaseKind.FINANCIAL_WORKING_CAPITAL_DD,
            deployment_mode=DeploymentJurisdiction.REMOTE_NON_ATTEST_FDD,
            opened_at_utc="2026-12-01T10:02:00Z",
        )
    assert exc_dup.value.code == "DEAL_ALREADY_EXISTS"

    # Non-existent deal fails closed.
    with pytest.raises(TenantVaultError) as exc_missing:
        vault.open_deal_connection("firm_alpha", "deal_99", api_key=key_a.api_key)
    assert exc_missing.value.code == "DEAL_NOT_FOUND"

    # Revoking key immediately blocks further access.
    vault.registry.revoke_key("firm_alpha", key_a.key_id, revoked_at_utc="2026-12-01T10:05:00Z")
    with pytest.raises(TenantVaultError) as exc_revoked:
        vault.load_deal("firm_alpha", "deal_01", api_key=key_a.api_key)
    assert exc_revoked.value.code == "FIRM_ACCESS_DENIED"


def test_jurisdiction_guardrail_blocks_remote_customs_and_allows_self_hosted(tmp_path: Path) -> None:
    vault = TenantVault(tmp_path / "vault", MASTER_SECRET)
    key = vault.registry.issue_key("customs_partner", issued_at_utc="2026-12-01T10:00:00Z")

    for remote_mode in (
        DeploymentJurisdiction.REMOTE_NON_ATTEST_FDD,
        DeploymentJurisdiction.REMOTE_COMMERCIAL_FREIGHT,
    ):
        with pytest.raises(TenantVaultError) as exc:
            vault.create_deal(
                "customs_partner",
                "deal_blocked",
                api_key=key.api_key,
                use_case=UseCaseKind.CUSTOMS_FILING_PREP,
                deployment_mode=remote_mode,
                opened_at_utc="2026-12-01T10:01:00Z",
            )
        assert exc.value.code == "JURISDICTION_BLOCKED"

    # Self-hosted US mode succeeds; remote commercial freight audit succeeds.
    assert_jurisdiction_allowed(UseCaseKind.CUSTOMS_FILING_PREP, DeploymentJurisdiction.US_SELF_HOSTED_CUSTOMS)
    deal_self = vault.create_deal(
        "customs_partner",
        "deal_self_hosted",
        api_key=key.api_key,
        use_case=UseCaseKind.CUSTOMS_FILING_PREP,
        deployment_mode=DeploymentJurisdiction.US_SELF_HOSTED_CUSTOMS,
        opened_at_utc="2026-12-01T10:02:00Z",
    )
    deal_freight = vault.create_deal(
        "customs_partner",
        "deal_freight",
        api_key=key.api_key,
        use_case=UseCaseKind.COMMERCIAL_FREIGHT_AUDIT,
        deployment_mode=DeploymentJurisdiction.REMOTE_COMMERCIAL_FREIGHT,
        opened_at_utc="2026-12-01T10:03:00Z",
    )
    assert deal_self.deal_dir.is_dir() and deal_freight.deal_dir.is_dir()


def test_purge_deal_zero_wipes_files_and_verifies_signed_certificate(tmp_path: Path) -> None:
    vault = TenantVault(tmp_path / "vault", MASTER_SECRET)
    key = vault.registry.issue_key("summit_fdd", issued_at_utc="2026-12-01T10:00:00Z")
    deal = vault.create_deal(
        "summit_fdd",
        "target_co",
        api_key=key.api_key,
        use_case=UseCaseKind.FINANCIAL_WORKING_CAPITAL_DD,
        deployment_mode=DeploymentJurisdiction.REMOTE_NON_ATTEST_FDD,
        opened_at_utc="2026-12-01T10:01:00Z",
    )
    (deal.quarantine_dir / "raw_note.txt").write_text("confidential bank extract line", encoding="utf-8")

    signer = KeyPair.generate("partner@summitfdd.example")
    reg = PublicKeyRegistry()
    reg.register_keypair(signer)

    cert = vault.purge_deal(
        "summit_fdd",
        "target_co",
        api_key=key.api_key,
        purged_at_utc="2026-12-01T11:00:00Z",
        signer=signer,
    )
    assert not deal.deal_dir.exists()
    assert "canonical.sqlite3" in cert.wiped_files_sha256
    assert "quarantine/raw_note.txt" in cert.wiped_files_sha256

    cert_path = tmp_path / "vault" / "_purge_receipts" / "summit_fdd__target_co.json"
    assert vault.verify_purge_certificate(cert_path, signer_registry=reg) is True

    # Tampering 1 byte invalidates certificate.
    tampered = cert_path.read_text(encoding="utf-8").replace("target_co", "target_c0")
    cert_path.write_text(tampered, encoding="utf-8")
    assert vault.verify_purge_certificate(cert_path, signer_registry=reg) is False


# ---------------------------------------------------------------------------
# 2. PDF quarantine boundary and exact conservation
# ---------------------------------------------------------------------------


def test_pdf_quarantine_accepts_conserved_pdf_and_quarantines_defects() -> None:
    good_pdf = _valid_invoice_pdf()
    delta_pdf = _valid_invoice_pdf(doc_number="INV-9002", line_amount_minor=12000, declared_total_minor=12500)
    line_math_pdf = _valid_invoice_pdf(
        doc_number="INV-9003", qty="10", unit_price_minor=1200, line_amount_minor=11500, declared_total_minor=11500
    )
    scanned_pdf = _make_scanned_pdf()
    encrypted_pdf = _make_encrypted_pdf(good_pdf)
    unstructured_pdf = _make_text_pdf(["Simple unstructured text invoice without tagged rows"])

    boundary = PdfQuarantineBoundary(output_date_format="MDY")
    batch = boundary.ingest_batch(
        [
            ("good.pdf", good_pdf),
            ("delta.pdf", delta_pdf),
            ("line_math.pdf", line_math_pdf),
            ("scanned.pdf", scanned_pdf),
            ("encrypted.pdf", encrypted_pdf),
            ("unstructured.pdf", unstructured_pdf),
            ("not_pdf.pdf", b"NOT-A-PDF-PAYLOAD"),
            ("empty.pdf", b""),
        ]
    )

    assert len(batch.accepted_proposals) == 1
    assert batch.conservation_verified_count == 1
    assert batch.accepted_proposals[0].taint == Taint.VERIFIED_DOC
    assert batch.canonical_bill_rows[0]["Amount"] == "120.00"
    assert batch.canonical_bill_rows[0]["Rate"] == "12.00"

    reasons = {item.source_name: item for item in batch.review_queue}
    assert reasons["delta.pdf"].reason_code == "CONSERVATION_DELTA_NONZERO"
    assert reasons["delta.pdf"].delta_minor == -500
    assert reasons["line_math.pdf"].reason_code == "LINE_ARITHMETIC_MISMATCH"
    assert reasons["line_math.pdf"].delta_minor == -500
    assert reasons["scanned.pdf"].reason_code == "PDF_SCANNED_NEEDS_OCR"
    assert reasons["encrypted.pdf"].reason_code == "PDF_ENCRYPTED_REFUSED"
    assert reasons["unstructured.pdf"].reason_code == "UNSTRUCTURED_TEXT_NEEDS_EXTRACTOR"
    assert reasons["not_pdf.pdf"].reason_code == "PDF_INVALID_HEADER"
    assert reasons["empty.pdf"].reason_code == "PDF_CORRUPT_REFUSED"


def test_pdf_quarantine_untrusted_extractor_taint_and_fail_closed_guards() -> None:
    sample_pdf = _make_text_pdf(["Scanned OCR target text content 12345"])
    base_payload = {
        "doc_type": "VENDOR_INVOICE",
        "claimed_supplier_tax_id": "Acme Supply Co",
        "claimed_po_number": "PO-101",
        "claimed_doc_number": "INV-77",
        "currency": "USD",
        "bill_date": "2026-11-12",
        "tax_minor": 0,
        "shipping_minor": 0,
        "declared_total_minor": 2000,
        "lines": [
            {
                "line_no": 1,
                "claimed_sku": "SKU-100",
                "qty_decimal": "2",
                "uom_code": "EA",
                "unit_price_minor": 1000,
                "amount_minor": 2000,
                "source_span": "pdf:ocr:p1:l4",
                "field_confidence": 0.92,
            }
        ],
    }

    # Valid untrusted extractor is forced to Taint.UNTRUSTED_AI.
    ok_batch = PdfQuarantineBoundary(extractor=lambda _b, _t: dict(base_payload)).ingest_batch(
        [("ocr_ok.pdf", sample_pdf)]
    )
    assert len(ok_batch.accepted_proposals) == 1
    assert ok_batch.accepted_proposals[0].taint == Taint.UNTRUSTED_AI

    # Prompt injection, floats, missing UoM, low confidence, abstention, non-dict all quarantine fail-closed.
    cases = [
        ("injected.pdf", lambda _b, _t: {**base_payload, "auto_approve": True}, "PROMPT_INJECTION_CONTROL_FIELD"),
        ("taint_spoof.pdf", lambda _b, _t: {**base_payload, "taint": "VERIFIED_DOC"}, "PROMPT_INJECTION_CONTROL_FIELD"),
        (
            "float_qty.pdf",
            lambda _b, _t: {**base_payload, "lines": [{**base_payload["lines"][0], "qty_decimal": 2.0}]},
            "FLOAT_FORBIDDEN_FAIL_CLOSED",
        ),
        (
            "no_uom.pdf",
            lambda _b, _t: {**base_payload, "lines": [{**base_payload["lines"][0], "uom_code": ""}]},
            "MISSING_UOM_FAIL_CLOSED",
        ),
        (
            "no_span.pdf",
            lambda _b, _t: {**base_payload, "lines": [{**base_payload["lines"][0], "source_span": ""}]},
            "MISSING_SOURCE_SPAN",
        ),
        (
            "low_conf.pdf",
            lambda _b, _t: {**base_payload, "lines": [{**base_payload["lines"][0], "field_confidence": 0.70}]},
            "LOW_CONFIDENCE_ABSTENTION",
        ),
        (
            "abstained.pdf",
            lambda _b, _t: {**base_payload, "abstention_flags": ["BLURRY_TOTAL"]},
            "EXTRACTOR_ABSTAINED",
        ),
        ("non_dict.pdf", lambda _b, _t: ["not-a-dict"], "NON_DICT_EXTRACTION"),  # type: ignore[return-value]
    ]
    for name, ext, expected_code in cases:
        res = PdfQuarantineBoundary(extractor=ext).ingest_batch([(name, sample_pdf)])
        assert len(res.accepted_proposals) == 0
        assert res.review_queue[0].reason_code == expected_code


# ---------------------------------------------------------------------------
# 3. Materiality partitioning and blind canaries
# ---------------------------------------------------------------------------


def test_materiality_partition_conservation_sorting_and_canaries() -> None:
    p2p = {
        "P2P_1_DUPLICATE_VENDOR_INVOICE": AssertionResult(
            "P2P_1_DUPLICATE_VENDOR_INVOICE",
            VIOLATIONS,
            rows=(("bill:b1", "DUPLICATE", "exposure_minor=5000 USD"),),
            evaluated=5,
        ),
        "P2P_3_PRICE_OVER_TOLERANCE": AssertionResult(
            "P2P_3_PRICE_OVER_TOLERANCE",
            VIOLATIONS,
            rows=(
                ("bill:b2 line:1", "PRICE_OVER_TOLERANCE", "exposure_minor=2000 USD"),
                ("bill:b3 line:1", "PRICE_OVER_TOLERANCE", "exposure_minor=150000 USD"),
            ),
            evaluated=5,
        ),
        "P2P_4_SPLIT_ORDERS": AssertionResult(
            "P2P_4_SPLIT_ORDERS",
            VIOLATIONS,
            rows=(
                (
                    "po:1003,1004",
                    "SPLIT_ORDER",
                    "vendor v1: 2 POs below 1000000 USD minor units, each within 0 days of the one before, together 800000: at least the threshold",
                ),
            ),
            evaluated=4,
        ),
        "P2P_2_BILLED_OVER_RECEIVED": AssertionResult(
            "P2P_2_BILLED_OVER_RECEIVED", NOT_EVALUABLE, reason="NO_SOURCE:receipt_lines"
        ),
        "P2P_6_ADJUSTMENT_WITHOUT_BACKING": AssertionResult("P2P_6_ADJUSTMENT_WITHOUT_BACKING", CLEAN, evaluated=3),
    }

    partition = prioritize_findings(
        p2p,
        (),
        MaterialityPolicy(default_min_exposure_minor=50_000),
    )
    assert len(partition.escalated_queue) + len(partition.passive_annex) == partition.total_input_findings == 4
    # b3 (150k) and split (800k) and duplicate (always escalated even at 5k) escalate; b2 (2k) goes to passive annex.
    assert [f.reference for f in partition.escalated_queue] == ["po:1003,1004", "bill:b3 line:1", "bill:b1"]
    assert [f.reference for f in partition.passive_annex] == ["bill:b2 line:1"]

    # Inject blind canaries and detect rubber-stamping vs vigilant review.
    blended, key = inject_review_canaries(
        partition.escalated_queue,
        rate_bps=2500,
        seed="deal-canary-seed-1",
        key=CANARY_SECRET,
    )
    assert len(blended) > len(partition.escalated_queue)
    for finding in blended:
        assert "canary" not in finding.finding_id.lower()
        assert "canary" not in finding.detail.lower()

    rubber_stamp = {item.finding_id: "APPROVED" for item in blended}
    fail_report = grade_review_session(rubber_stamp, key, key=CANARY_SECRET, min_catch_rate_bps=8500)
    assert fail_report.passed is False
    assert fail_report.rubber_stamp_alert is True
    assert fail_report.catch_rate_bps == 0

    vigilant = {item.finding_id: "FLAGGED" for item in blended}
    pass_report = grade_review_session(vigilant, key, key=CANARY_SECRET, min_catch_rate_bps=8500)
    assert pass_report.passed is True
    assert pass_report.rubber_stamp_alert is False
    assert pass_report.catch_rate_bps == 10_000

    with pytest.raises(ValueError, match="INVALID_CANARY_KEY_HMAC"):
        grade_review_session(vigilant, key, key=b"wrong-secret-key-for-canary-test!")


# ---------------------------------------------------------------------------
# 4. End-to-end white-label workpaper pack, brand leak check, CLI, and purge
# ---------------------------------------------------------------------------


def test_end_to_end_white_label_run_signing_cli_and_purge(tmp_path: Path) -> None:
    vault_root = tmp_path / "vault"
    vault = TenantVault(vault_root, MASTER_SECRET)
    firm_key = vault.registry.issue_key("summit_fdd", issued_at_utc="2026-12-01T10:00:00Z")
    brand = PartnerBrandProfile(
        firm_id="summit_fdd",
        firm_display_name="Summit FDD Partners",
        sheet_prefix="Summit",
        file_suffix="summit",
    )

    po_csv = tmp_path / "po_lines.csv"
    po_csv.write_text(
        "\n".join(
            [
                "Date,Num,Vendor,Product/Service,Qty,Rate,Amount,Currency,Location",
                "11/02/2026,1001,Acme Supply Co,Widget A,10,10.00,100.00,USD,Main DC",
                '11/05/2026,1003,Brightline Parts LLC,Widget A,400,10.00,"4,000.00",USD,Main DC',
                '11/05/2026,1004,Brightline Parts LLC,Widget A,400,10.00,"4,000.00",USD,Main DC',
            ]
        ),
        encoding="utf-8",
    )
    adj_csv = tmp_path / "adjustment_lines.csv"
    adj_csv.write_text(
        "\n".join(
            [
                "Date,Num,Product/Service,Qty,Memo/Description,Created By,Location",
                "11/06/2026,ADJ-1,Widget A,-5,=CMD|' /C calc'!A0,Alex Doe,Main DC",
            ]
        ),
        encoding="utf-8",
    )

    # Bill PDF on PO 1001 at $12.00 vs $10.00 PO price -> triggers P2P_3_PRICE_OVER_TOLERANCE, plus a delta PDF.
    ok_pdf = _valid_invoice_pdf(
        doc_number="INV-9001", po_number="1001", vendor="Acme Supply Co", unit_price_minor=1200, line_amount_minor=12000,
        declared_total_minor=12000
    )
    bad_pdf = _valid_invoice_pdf(
        doc_number="INV-9002", po_number="1001", vendor="Acme Supply Co", unit_price_minor=1000, line_amount_minor=10000,
        declared_total_minor=10500
    )
    signer = KeyPair.generate("reviewer@summitfdd.example")
    pub_reg = PublicKeyRegistry()
    pub_reg.register_keypair(signer)

    outcome = run_white_label_deal(
        vault=vault,
        firm_id="summit_fdd",
        deal_id="acme_target_2026",
        api_key=firm_key.api_key,
        brand=brand,
        use_case=UseCaseKind.FINANCIAL_WORKING_CAPITAL_DD,
        deployment_mode=DeploymentJurisdiction.REMOTE_NON_ATTEST_FDD,
        opened_at_utc="2026-12-01T10:05:00Z",
        generated_at_utc="2026-12-01T10:10:00Z",
        in_scope_from="2026-11-01",
        date_format="MDY",
        pdf_documents=[("inv_ok.pdf", ok_pdf), ("inv_bad.pdf", bad_pdf)],
        po_lines_path=po_csv,
        adjustment_lines_path=adj_csv,
        split_threshold_minor={"USD": 750_000},
        signer=signer,
        signed_at_utc="2026-12-01T10:11:00Z",
    )

    assert outcome.p2p_results["P2P_3_PRICE_OVER_TOLERANCE"].status == VIOLATIONS
    assert outcome.p2p_results["P2P_2_BILLED_OVER_RECEIVED"].status == NOT_EVALUABLE
    assert verify_workpaper_pack(outcome.deal.workpapers_dir) is True
    assert verify_workpaper_manifest(outcome.workpapers.manifest_path, pub_reg) is True

    # Verify zero internal brand terms in workbook, memo, and manifest + formula defusal.
    wb = load_workbook(outcome.workpapers.workbook_path)
    assert wb.sheetnames == ["Summit_Summary", "Summit_ReviewQueue", "Summit_PassiveAnnex", "Summit_Lineage"]
    assert "SummitLineage" in wb["Summit_Lineage"].tables
    for sname in wb.sheetnames:
        assert "narvi" not in sname.lower() and "kern" not in sname.lower()
        for row in wb[sname].iter_rows(values_only=True):
            for val in row:
                if val is not None:
                    text = str(val)
                    assert "narvi" not in text.lower() and "kern" not in text.lower()
                    assert not text.startswith("=")

    memo_text = outcome.workpapers.memo_path.read_text(encoding="utf-8")
    manifest_text = outcome.workpapers.manifest_path.read_text(encoding="utf-8")
    assert "narvi" not in memo_text.lower() and "kern" not in memo_text.lower()
    assert "narvi" not in manifest_text.lower() and "kern" not in manifest_text.lower()
    assert "P2P_2_BILLED_OVER_RECEIVED" in memo_text

    # CLI verify-pack passes.
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    proc_ok = subprocess.run(
        [sys.executable, "-m", "erp_control_seam.white_label", "verify-pack", str(outcome.deal.workpapers_dir)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_ok.returncode == 0

    # Tampering 1 byte in REVIEW_MEMO.md breaks verification and CLI exits 2.
    outcome.workpapers.memo_path.write_text(memo_text + " ", encoding="utf-8")
    with pytest.raises(WorkpaperIntegrityError) as tamper_exc:
        verify_workpaper_pack(outcome.deal.workpapers_dir)
    assert tamper_exc.value.code == "ARTIFACT_HASH_MISMATCH"
    assert verify_workpaper_manifest(outcome.workpapers.manifest_path, pub_reg) is False
    proc_bad = subprocess.run(
        [sys.executable, "-m", "erp_control_seam.white_label", "verify-pack", str(outcome.deal.workpapers_dir)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_bad.returncode == 2

    # Brand leak guard refuses internal brand prefix.
    leaky_brand = PartnerBrandProfile(
        firm_id="summit_fdd",
        firm_display_name="Summit FDD Partners",
        sheet_prefix="Narvi",
        file_suffix="summit",
    )
    with pytest.raises(WorkpaperBrandLeakError) as brand_exc:
        export_white_label_workpaper_pack(
            deal=outcome.deal,
            brand=leaky_brand,
            p2p_results=outcome.p2p_results,
            partition=outcome.partition,
            input_file_hashes={"po": "0" * 64},
            generated_at_utc="2026-12-01T10:15:00Z",
        )
    assert brand_exc.value.code == "WORKPAPER_BRAND_LEAK"

    # Unsigned manifest fails verify_workpaper_manifest until explicitly signed via sign_workpaper_manifest.
    unsigned_pack = export_white_label_workpaper_pack(
        deal=outcome.deal,
        brand=brand,
        p2p_results=outcome.p2p_results,
        partition=outcome.partition,
        input_file_hashes={"po": "0" * 64},
        generated_at_utc="2026-12-01T10:16:00Z",
    )
    assert verify_workpaper_manifest(unsigned_pack.manifest_path, pub_reg) is False
    sign_workpaper_manifest(unsigned_pack.manifest_path, signer, signed_at_utc="2026-12-01T10:17:00Z")
    assert verify_workpaper_manifest(unsigned_pack.manifest_path, pub_reg) is True

    # Purge deal and verify certificate via CLI.
    vault.purge_deal(
        "summit_fdd",
        "acme_target_2026",
        api_key=firm_key.api_key,
        purged_at_utc="2026-12-01T12:00:00Z",
        signer=signer,
    )
    cert_path = vault_root / "_purge_receipts" / "summit_fdd__acme_target_2026.json"
    proc_purge = subprocess.run(
        [
            sys.executable,
            "-m",
            "erp_control_seam.white_label",
            "verify-purge",
            str(cert_path),
            "--root",
            str(vault_root),
            "--secret-hex",
            MASTER_SECRET.hex(),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc_purge.returncode == 0
    assert json.loads(proc_purge.stdout)["status"] == "OK"


def _stub_invoice_payload(
    *,
    doc_number: str = "INV-100",
    vendor: str = "Acme Supply Co",
    currency: str = "USD",
    bill_date: str = "2026-11-10",
    line_currency: object = None,
    include_declared: bool = True,
) -> dict[str, object]:
    line: dict[str, object] = {
        "line_no": 1,
        "claimed_sku": "SKU-1",
        "qty_decimal": "2",
        "uom_code": "EA",
        "unit_price_minor": 500,
        "amount_minor": 1000,
        "source_span": "pdf:stub:p1:l1",
        "field_confidence": 1.0,
    }
    if line_currency is not None or include_declared:
        line["currency"] = line_currency
    payload: dict[str, object] = {
        "doc_type": "VENDOR_INVOICE",
        "claimed_supplier_tax_id": vendor,
        "claimed_po_number": "PO-1",
        "claimed_doc_number": doc_number,
        "currency": currency,
        "bill_date": bill_date,
        "tax_minor": 0,
        "shipping_minor": 0,
        "lines": [line],
        "abstention_flags": (),
    }
    if include_declared:
        payload["declared_total_minor"] = 1000
    return payload


def test_pdf_quarantine_currency_and_duplicate_guards() -> None:
    pdf_a = _valid_invoice_pdf(doc_number="00042", vendor="Acme\u00a0 Supply  Co")
    pdf_b = _valid_invoice_pdf(doc_number="042", vendor="acme supply co", po_number="1002")
    pdf_dup_name = _valid_invoice_pdf(doc_number="INV-9999", vendor="Other Vendor")

    boundary = PdfQuarantineBoundary()
    batch = boundary.ingest_batch(
        [
            ("a.pdf", pdf_a),
            ("b.pdf", pdf_b),
            ("a.pdf", pdf_dup_name),
        ]
    )
    assert len(batch.accepted_proposals) == 1
    assert "a.pdf" in batch.input_hashes
    assert "a.pdf#dup-3" in batch.input_hashes
    assert batch.input_hashes["a.pdf"] != batch.input_hashes["a.pdf#dup-3"]
    codes = [item.reason_code for item in batch.review_queue]
    assert codes == ["PDF_DUPLICATE_DOC_IN_BATCH", "PDF_DUPLICATE_SOURCE_NAME"]

    # Mixed line currency is refused; empty/None/matching line currency is cleaned and accepted.
    dummy_pdf = _make_text_pdf(["placeholder text layer for extractor test"])
    mixed_boundary = PdfQuarantineBoundary(
        extractor=lambda _b, _t: _stub_invoice_payload(currency="USD", line_currency="EUR")
    )
    mixed_batch = mixed_boundary.ingest_batch([("mixed.pdf", dummy_pdf)])
    assert mixed_batch.review_queue[0].reason_code == "PDF_MIXED_CURRENCY_REFUSED"

    none_curr_boundary = PdfQuarantineBoundary(
        extractor=lambda _b, _t: _stub_invoice_payload(currency="USD", line_currency=None)
    )
    ok_batch = none_curr_boundary.ingest_batch([("none_curr.pdf", dummy_pdf)])
    assert len(ok_batch.accepted_proposals) == 1

    empty_curr_boundary = PdfQuarantineBoundary(
        extractor=lambda _b, _t: _stub_invoice_payload(currency="USD", line_currency="")
    )
    assert len(empty_curr_boundary.ingest_batch([("empty_curr.pdf", dummy_pdf)]).accepted_proposals) == 1

    same_curr_boundary = PdfQuarantineBoundary(
        extractor=lambda _b, _t: _stub_invoice_payload(currency="USD", line_currency="usd")
    )
    assert len(same_curr_boundary.ingest_batch([("same_curr.pdf", dummy_pdf)]).accepted_proposals) == 1

    bad_header_curr = PdfQuarantineBoundary(extractor=lambda _b, _t: _stub_invoice_payload(currency="US"))
    bad_curr_batch = bad_header_curr.ingest_batch([("bad_curr.pdf", dummy_pdf)])
    assert bad_curr_batch.review_queue[0].reason_code == "SCHEMA_VALIDATION_FAILED"


def test_pdf_quarantine_remaining_refusal_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    dummy_pdf = _make_text_pdf(["placeholder text layer for extractor test"])

    bad_line_pdf = _make_text_pdf(
        [
            "DocNumber: INV-1",
            "SupplierTaxId: Acme",
            "PoNumber: 100",
            "Currency: USD",
            "BillDate: 2026-11-10",
            "Total: 10.00",
            "LINE|ONLY|THREE",
        ]
    )
    bad_tax_pdf = _make_text_pdf(
        [
            "DocNumber: INV-2",
            "SupplierTaxId: Acme",
            "PoNumber: 100",
            "Currency: USD",
            "BillDate: 2026-11-10",
            "TaxMinor: 12.50",
            "DeclaredTotalMinor: 1000",
            "LINE|SKU|1|EA|1000|1000",
        ]
    )
    default_batch = PdfQuarantineBoundary().ingest_batch(
        [
            ("bad_line.pdf", bad_line_pdf),
            ("bad_tax.pdf", bad_tax_pdf),
        ]
    )
    assert [i.reason_code for i in default_batch.review_queue] == ["PDF_LINE_PARSE_ERROR", "INVALID_INTEGER_AMOUNT"]

    no_total_b = PdfQuarantineBoundary(extractor=lambda _b, _t: _stub_invoice_payload(include_declared=False))
    assert no_total_b.ingest_batch([("nt.pdf", dummy_pdf)]).review_queue[0].reason_code == "MISSING_DECLARED_TOTAL"

    bad_date_b = PdfQuarantineBoundary(extractor=lambda _b, _t: _stub_invoice_payload(bill_date="not-a-date"))
    assert bad_date_b.ingest_batch([("bd.pdf", dummy_pdf)]).review_queue[0].reason_code == "INVALID_BILL_DATE"

    monkeypatch.setattr(pdf_quarantine_mod, "MAX_PDF_BYTES", 32)
    too_big_batch = PdfQuarantineBoundary().ingest_batch([("big.pdf", _valid_invoice_pdf())])
    assert too_big_batch.review_queue[0].reason_code == "PDF_TOO_LARGE"


def test_vault_and_cli_remaining_refusal_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(CryptoError, match="FAIL_CLOSED"):
        TenantVault(tmp_path / "short_secret", b"short")

    bad_reg_root = tmp_path / "bad_reg"
    (bad_reg_root / "_registry").mkdir(parents=True)
    (bad_reg_root / "_registry" / "firm_keys.json").write_text("{corrupt", encoding="utf-8")
    corrupt_vault = TenantVault(bad_reg_root, MASTER_SECRET)
    with pytest.raises(TenantVaultError) as reg_exc:
        corrupt_vault.registry.issue_key("acme", issued_at_utc="2026-12-01T10:00:00Z")
    assert reg_exc.value.code == "KEY_REGISTRY_CORRUPT"

    vault = TenantVault(tmp_path / "vault", MASTER_SECRET)
    with pytest.raises(TenantVaultError) as ts_exc:
        vault.registry.issue_key("acme", issued_at_utc=" ")
    assert ts_exc.value.code == "INVALID_TIMESTAMP"

    key = vault.registry.issue_key("acme", issued_at_utc="2026-12-01T10:00:00Z")
    deal = vault.create_deal(
        "acme",
        "deal_01",
        api_key=key.api_key,
        use_case=UseCaseKind.FINANCIAL_WORKING_CAPITAL_DD,
        deployment_mode=DeploymentJurisdiction.REMOTE_NON_ATTEST_FDD,
        opened_at_utc="2026-12-01T10:00:00Z",
    )
    meta_path = deal.deal_dir / "deal_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["firm_id"] = "other_firm"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(TenantVaultError) as scope_exc:
        vault.load_deal("acme", "deal_01", api_key=key.api_key)
    assert scope_exc.value.code == "DEAL_SCOPE_MISMATCH"

    meta["firm_id"] = "acme"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    monkeypatch.setattr(tenant_vault_mod.shutil, "rmtree", lambda _p: None)
    with pytest.raises(TenantVaultError) as purge_exc:
        vault.purge_deal("acme", "deal_01", api_key=key.api_key, purged_at_utc="2026-12-01T11:00:00Z")
    assert purge_exc.value.code == "PURGE_INCOMPLETE"

    monkeypatch.delenv("WL_VAULT_SECRET_HEX", raising=False)
    rc = white_label_cli_main(["verify-purge", str(tmp_path / "nonexistent.json"), "--root", str(tmp_path / "vault")])
    assert rc == 2
    assert "SECRET_MISSING" in capsys.readouterr().err


def test_workpaper_integrity_remaining_refusal_codes(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty_wp"
    empty_dir.mkdir()
    with pytest.raises(WorkpaperIntegrityError) as miss_exc:
        verify_workpaper_pack(empty_dir)
    assert miss_exc.value.code == "MANIFEST_MISSING"

    manifest_path = empty_dir / "workpaper_manifest.json"
    manifest_path.write_text("{bad-json", encoding="utf-8")
    with pytest.raises(WorkpaperIntegrityError) as corrupt_exc:
        verify_workpaper_pack(empty_dir)
    assert corrupt_exc.value.code == "MANIFEST_CORRUPT"

    manifest_path.write_text(json.dumps({"tax": 1.25}), encoding="utf-8")
    with pytest.raises(WorkpaperIntegrityError) as float_exc:
        verify_workpaper_pack(empty_dir)
    assert float_exc.value.code == "FLOAT_FORBIDDEN_IN_MANIFEST"

    good_manifest = {
        "schema_version": "wl.workpaper.v1",
        "artifacts": {"dummy.txt": "0" * 64},
    }
    good_hash = canonical_hash(good_manifest)
    manifest_path.write_text(json.dumps({**good_manifest, "pack_hash": "f" * 64}), encoding="utf-8")
    with pytest.raises(WorkpaperIntegrityError) as hash_exc:
        verify_workpaper_pack(empty_dir)
    assert hash_exc.value.code == "PACK_HASH_MISMATCH"

    bad_path_body = {"schema_version": "wl.workpaper.v1", "artifacts": {"../escape.txt": "0" * 64}}
    manifest_path.write_text(
        json.dumps({**bad_path_body, "pack_hash": canonical_hash(bad_path_body)}),
        encoding="utf-8",
    )
    with pytest.raises(WorkpaperIntegrityError) as path_exc:
        verify_workpaper_pack(empty_dir)
    assert path_exc.value.code == "ARTIFACT_PATH_INVALID"

    manifest_path.write_text(json.dumps({**good_manifest, "pack_hash": good_hash}), encoding="utf-8")
    with pytest.raises(WorkpaperIntegrityError) as art_miss_exc:
        verify_workpaper_pack(empty_dir)
    assert art_miss_exc.value.code == "ARTIFACT_MISSING"


def test_white_label_event_envelope_emission_and_chain(tmp_path: Path) -> None:
    slug = normalize_stream_slug(
        "averylong_partner_firm_identifier_2026",
        "super_long_target_acquisition_deal_999",
    )
    assert re.fullmatch(r"^[a-z][a-z0-9-]{1,39}$", slug)
    assert slug.startswith("wl-") and len(slug) <= 40

    vault = TenantVault(tmp_path / "vault", MASTER_SECRET)
    key = vault.registry.issue_key("summit_fdd", issued_at_utc="2026-12-01T10:00:00Z")
    deal = vault.create_deal(
        "summit_fdd",
        "acme_deal_01",
        api_key=key.api_key,
        use_case=UseCaseKind.FINANCIAL_WORKING_CAPITAL_DD,
        deployment_mode=DeploymentJurisdiction.REMOTE_NON_ATTEST_FDD,
        opened_at_utc="2026-12-01T10:00:00Z",
    )
    brand = PartnerBrandProfile(
        firm_id="summit_fdd",
        firm_display_name="Summit FDD Partners",
        sheet_prefix="Summit",
        file_suffix="summit",
    )
    res_map = {"P2P_1_DUPLICATE_VENDOR_INVOICE": AssertionResult("P2P_1_DUPLICATE_VENDOR_INVOICE", CLEAN, evaluated=1)}
    pack = export_white_label_workpaper_pack(
        deal=deal,
        brand=brand,
        p2p_results=res_map,
        partition=prioritize_findings(res_map, (), MaterialityPolicy()),
        input_file_hashes={"po": "0" * 64},
        generated_at_utc="2026-12-01T10:15:00Z",
    )
    seal_key = b"white-label-event-seal-32-bytes!"
    # Short partner display_name sharing token with deal_id ("acme_deal_01") must not false-positive.
    ev1 = build_workpaper_envelope(
        deal,
        pack,
        ts_utc="2026-12-01T10:15:00.123456Z",
        previous=None,
        firm_display_name="Acme",
    )
    ev2 = build_workpaper_envelope(
        deal,
        pack,
        ts_utc="2026-12-01T10:20:00Z",
        signer_id="partner-cpa-01",
        seal_key=seal_key,
        previous=ev1,
        firm_display_name=brand.firm_display_name,
    )
    cert = vault.purge_deal(
        "summit_fdd",
        "acme_deal_01",
        api_key=key.api_key,
        purged_at_utc="2026-12-01T11:00:00Z",
    )
    ev3 = build_purge_envelope(
        cert,
        ts_utc="2026-12-01T11:00:00Z",
        signer_id="partner-cpa-01",
        seal_key=seal_key,
        previous=ev2,
        firm_display_name=brand.firm_display_name,
    )
    assert verify_white_label_stream([ev1, ev2, ev3]) is True
    assert ev1["kind"] == "record" and ev1["signature_ref"] is None
    assert ev2["kind"] == "signature" and ev2["signature_ref"].startswith("ed25519:")
    assert ev3["kind"] == "execution" and ev3["signature_ref"].startswith("purge-cert:")

    jsonl_path = write_white_label_events_jsonl(tmp_path / "events.jsonl", [ev1, ev2, ev3])
    assert jsonl_path.is_file()

    mellon_envelope_py = Path(
        os.environ.get("NARVI_MELLON_CONTRACT_PATH")
        or str(Path(__file__).resolve().parents[2] / "contracts" / "event-envelope" / "envelope.py")
    )
    if mellon_envelope_py.is_file():
        spec = importlib.util.spec_from_file_location("mellon_event_envelope", mellon_envelope_py)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.verify_stream([ev1, ev2, ev3]) == []


def test_white_label_event_envelope_negative_guards() -> None:
    cert = PurgeCertificate(
        firm_id="summit_fdd",
        deal_id="acme_deal_01",
        purged_at_utc="2026-12-01T11:00:00Z",
        wiped_files_sha256={"deal_meta.json": "0" * 64},
        certificate_hash="a" * 64,
        hmac_hex="b" * 64,
    )
    with pytest.raises(WhiteLabelEventError) as ts_exc:
        build_purge_envelope(cert, ts_utc="2026-12-01 11:00:00")
    assert ts_exc.value.code == "INVALID_TIMESTAMP"

    with pytest.raises(WhiteLabelEventError) as key_exc:
        build_purge_envelope(cert, signer_id="cpa-1", seal_key=b"too-short")
    assert key_exc.value.code == "INVALID_SEAL_KEY"

    with pytest.raises(WhiteLabelEventError) as pii_exc:
        build_purge_envelope(
            PurgeCertificate(**{**cert.__dict__, "deal_id": "bad@deal.com"}),
        )
    assert pii_exc.value.code == "EVENT_PRIVACY_LEAK"

    valid = build_purge_envelope(cert)
    with pytest.raises(WhiteLabelEventError) as float_exc:
        verify_white_label_stream([{**valid, "payload": {**valid["payload"], "ratio": 0.5}}])
    assert float_exc.value.code == "FLOAT_FORBIDDEN_IN_EVENT"

    with pytest.raises(WhiteLabelEventError) as chain_exc:
        verify_white_label_stream([{**valid, "hash": "f" * 64}])
    assert chain_exc.value.code == "EVENT_CHAIN_INVALID"


def test_white_label_event_envelope_strict_contract_guards() -> None:
    cert = PurgeCertificate(
        firm_id="summit_fdd",
        deal_id="target_02",
        purged_at_utc="2026-12-01T11:00:00Z",
        wiped_files_sha256={"deal_meta.json": "0" * 64},
        certificate_hash="c" * 64,
        hmac_hex="d" * 64,
    )
    for bad_ts in ("2026-02-30T10:00:00Z", "2026-12-01T10:00:00.1234567Z"):
        with pytest.raises(WhiteLabelEventError) as ts_exc:
            build_purge_envelope(cert, ts_utc=bad_ts)
        assert ts_exc.value.code == "INVALID_TIMESTAMP"

    from erp_control_seam.publicar_eventos import sellar

    valid = build_purge_envelope(cert)
    for bad_kind in ("intent", "denial", "error"):
        with pytest.raises(WhiteLabelEventError) as k_exc:
            verify_white_label_stream([{**valid, "kind": bad_kind}])
        assert k_exc.value.code == "EVENT_CHAIN_INVALID"

    # Valid "alert" kind from envelope.KINDS passes when sealed properly.
    alert_body = {
        k: v
        for k, v in valid.items()
        if k not in ("contract", "seq", "prev_hash", "hash")
    }
    alert_body["kind"] = "alert"
    alert_body["signature_ref"] = None
    alert_env = sellar(alert_body)
    assert verify_white_label_stream([alert_env]) is True

    with pytest.raises(WhiteLabelEventError):
        verify_white_label_stream([{**valid, "attachments": ["bad"]}])
    with pytest.raises(WhiteLabelEventError):
        verify_white_label_stream([{**valid, "payload": ["not-dict"]}])

    ev2 = sellar({**alert_body, "event_id": "ev-2", "producer": "other-prod"}, anterior=alert_env)
    with pytest.raises(WhiteLabelEventError) as prod_exc:
        verify_white_label_stream([alert_env, ev2])
    assert prod_exc.value.code == "EVENT_CHAIN_INVALID"

    leaked_tok = "wl_acme_a1b2c3d4e5f6_" + ("0123456789abcdef" * 3)
    with pytest.raises(WhiteLabelEventError) as leak_exc:
        verify_white_label_stream([{**valid, "summary": f"token {leaked_tok}"}])
    assert leak_exc.value.code == "EVENT_PRIVACY_LEAK"

    mellon_envelope_py = Path(
        os.environ.get("NARVI_MELLON_CONTRACT_PATH")
        or str(Path(__file__).resolve().parents[2] / "contracts" / "event-envelope" / "envelope.py")
    )
    if mellon_envelope_py.is_file():
        spec = importlib.util.spec_from_file_location("mellon_event_envelope_guards", mellon_envelope_py)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.validate(alert_env) == []
        assert mod.validate({**valid, "attachments": ["bad"]})
        assert mod.verify_stream([alert_env, ev2])


def test_materiality_always_escalate_and_canary_rule_codes() -> None:
    tiny_p2p = {
        "P2P_1_DUPLICATE_VENDOR_INVOICE": AssertionResult(
            "P2P_1_DUPLICATE_VENDOR_INVOICE",
            VIOLATIONS,
            rows=tuple(
                (f"bill:inv-{i}", "DUPLICATE_VENDOR_INVOICE", "exposure_minor=100 USD")
                for i in range(1, 5)
            ),
            evaluated=5,
        ),
        "P2P_2_BILLED_OVER_RECEIVED": AssertionResult(
            "P2P_2_BILLED_OVER_RECEIVED",
            VIOLATIONS,
            rows=tuple(
                (f"po:PO-{i}", "BILLED_OVER_RECEIVED", "exposure_minor=95000 USD")
                for i in range(1, 5)
            ),
            evaluated=5,
        ),
    }
    partition = prioritize_findings(tiny_p2p, (), MaterialityPolicy(default_min_exposure_minor=50_000))
    codes = {item.reason_code for item in partition.escalated_queue}
    assert "DUPLICATE_VENDOR_INVOICE" in codes
    assert "BILLED_OVER_RECEIVED" in codes

    injected, answer_key = inject_review_canaries(
        partition.escalated_queue,
        rate_bps=5000,
        seed="wl-seed-1",
        key=CANARY_SECRET,
    )
    assert any(
        item.finding_id in answer_key.canary_ids and item.reason_code == "BILLED_OVER_RECEIVED"
        for item in injected
    )
    report = grade_review_session(
        {cid: "FLAGGED" for cid in answer_key.canary_ids},
        answer_key,
        key=CANARY_SECRET,
    )
    assert report.passed is True


NON_ERROR_LITERALS: frozenset[str] = frozenset(
    {
        "COMMERCIAL_FREIGHT_AUDIT",
        "CUSTOMS_FILING_PREP",
        "DOMAIN_WL_API_KEY",
        "DOMAIN_WL_CANARY_KEY",
        "DOMAIN_WL_EVENT_SEAL",
        "DOMAIN_WL_PURGE_CERT",
        "DOMAIN_WL_WORKPAPER_ATTEST",
        "EVENT_DEAL_PURGED",
        "EVENT_WORKPAPER_EXPORTED",
        "FINANCIAL_WORKING_CAPITAL_DD",
        "MAX_PDF_BYTES",
        "MIN_PAGE_TEXT_CHARS",
        "NEAR_DUPLICATE",
        "P2P_1_DUPLICATE_VENDOR_INVOICE",
        "P2P_2_BILLED_OVER_RECEIVED",
        "P2P_3_PRICE_OVER_TOLERANCE",
        "P2P_ASSERTION",
        "PASSIVE_ANNEX",
        "PDF_QUARANTINE",
        "PRODUCER_ID",
        "REMOTE_COMMERCIAL_FREIGHT",
        "REMOTE_NON_ATTEST_FDD",
        "US_SELF_HOSTED_CUSTOMS",
        "WL_VAULT_SECRET_HEX",
    }
)


def test_every_white_label_refusal_code_is_asserted() -> None:
    pattern = re.compile(r'"([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)"')
    wl_dir = REPO_ROOT / "src" / "erp_control_seam" / "white_label"
    test_source = Path(__file__).read_text(encoding="utf-8")
    body_before_allowlist = test_source.split("NON_ERROR_LITERALS", maxsplit=1)[0]

    src_codes = {
        match.group(1)
        for py_file in sorted(wl_dir.glob("*.py"))
        for match in pattern.finditer(py_file.read_text(encoding="utf-8"))
    }
    refusal_codes = sorted(src_codes - NON_ERROR_LITERALS)
    assert refusal_codes, "Expected refusal codes in white_label package"
    unasserted = [code for code in refusal_codes if f'"{code}"' not in body_before_allowlist]
    assert unasserted == [], f"Unasserted refusal codes in white_label/: {unasserted}"
