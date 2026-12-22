"""Cryptographic domain separation, narvi.wire.v1 validation, and Charter integrity."""

from __future__ import annotations

import dataclasses
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from erp_control_seam import crypto
from erp_control_seam.charter import GovernanceError, PolicyEvaluator
from erp_control_seam.crypto import (
    DOMAIN_APPROVAL,
    DOMAIN_CHARTER,
    DOMAIN_SITE_GATEWAY,
    CryptoError,
    KeyPair,
    PublicKeyRegistry,
    compute_domain_hmac,
    verify_domain_hmac,
)
from erp_control_seam.flexible_edge import DeterministicXmlParser, FlexibleEdgeRejection, UntrustedTransducerBoundary
from erp_control_seam.governance import ApprovalQueue, sign_human_approval
from erp_control_seam.subledger import SubledgerInvariantError
from erp_control_seam.wire import (
    BlindCountChallenge,
    BlindCountPayload,
    DocumentType,
    InboundDocumentProposal,
    LedgerOperation,
    ProposalLine,
    RiskTier,
    Taint,
    derive_risk_tier,
    line_amount_minor,
    normalize_decimal_str,
)

from stack import CLEARANCE_KEY, SUPPLIER_A, T0, close_stack, make_stack

LINE = {
    "line_no": 1,
    "claimed_sku": "SKU-1",
    "qty_decimal": "10",
    "uom_code": "EA",
    "unit_price_minor": 100,
    "source_span": "p1",
    "field_confidence": 0.99,
}
INVOICE = {
    "doc_type": "VENDOR_INVOICE",
    "claimed_supplier_tax_id": SUPPLIER_A,
    "claimed_po_number": "PO-100",
    "claimed_doc_number": "INV-100",
    "currency": "USD",
    "lines": [LINE],
}


def test_hmac_fails_closed_on_short_key_and_separates_domains() -> None:
    with pytest.raises(CryptoError):
        compute_domain_hmac(b"short-key", DOMAIN_SITE_GATEWAY, {"a": 1})

    secret = b"0123456789abcdef0123456789abcdef"
    sig_site = compute_domain_hmac(secret, DOMAIN_SITE_GATEWAY, {"event": "x"})
    assert verify_domain_hmac(secret, DOMAIN_SITE_GATEWAY, {"event": "x"}, sig_site)
    assert not verify_domain_hmac(secret, DOMAIN_SITE_GATEWAY, {"event": "x"}, None)

    # Every purpose has its own tag: even with one shared secret, a MAC never crosses to another purpose.
    tags = {name: value for name, value in vars(crypto).items() if name.startswith("DOMAIN_")}
    assert len(tags) == 11 and len(set(tags.values())) == len(tags)
    for name, tag in tags.items():
        assert verify_domain_hmac(secret, tag, {"event": "x"}, sig_site) is (name == "DOMAIN_SITE_GATEWAY")


def test_ed25519_domains_and_principals_are_strictly_isolated() -> None:
    cfo = KeyPair.generate("cfo@empresa.cl")
    buyer = KeyPair.generate("buyer@empresa.cl")
    reg = PublicKeyRegistry()
    reg.register_keypair(cfo)

    payload = {"doc": "PO-1", "amount": 1000}
    sig_charter = cfo.sign(DOMAIN_CHARTER, payload)
    assert reg.verify_principal(cfo.principal_id, DOMAIN_CHARTER, payload, sig_charter)
    assert not reg.verify_principal(cfo.principal_id, DOMAIN_APPROVAL, payload, sig_charter)
    sig_buyer = buyer.sign(DOMAIN_CHARTER, payload)
    assert not reg.verify_principal(buyer.principal_id, DOMAIN_CHARTER, payload, sig_buyer)
    assert not reg.verify_principal(cfo.principal_id, DOMAIN_CHARTER, payload, sig_buyer)
    assert not reg.verify_principal(cfo.principal_id, DOMAIN_CHARTER, payload, None)


def test_decimals_reject_floats_and_money_has_one_rounding_rule() -> None:
    assert normalize_decimal_str("12.5") == "12.5000"
    assert normalize_decimal_str(Decimal("100")) == "100.0000"
    assert normalize_decimal_str("0", allow_zero=True) == "0.0000"
    for bad in [12.5, True, False, "NaN", "Infinity", "-1", "0"]:
        with pytest.raises(ValueError):
            normalize_decimal_str(bad, allow_zero=False)

    # quantity x price, half-up to a whole minor unit, per line
    assert line_amount_minor(Decimal("10"), 1000) == 10_000
    assert line_amount_minor(Decimal("0.5"), 1) == 1
    assert line_amount_minor(Decimal("0.4999"), 1) == 0
    assert line_amount_minor(Decimal("2.5"), 3) == 8


def test_risk_tier_is_derived_from_the_operation_alone() -> None:
    assert derive_risk_tier(LedgerOperation.CREATE_DRAFT_PO) == RiskTier.REVERSIBLE_DRAFT
    assert derive_risk_tier(LedgerOperation.POST_VENDOR_BILL) == RiskTier.IRREVERSIBLE
    assert {derive_risk_tier(op) for op in LedgerOperation} == set(RiskTier)


def test_wire_forbids_extra_fields_and_missing_uom(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        InboundDocumentProposal.model_validate(
            {
                **INVOICE,
                "proposal_id": "prop-001",
                "taint": Taint.UNTRUSTED_AI,
                "source_sha256": "a" * 64,
                "doc_type": DocumentType.VENDOR_INVOICE,
                "risk_tier": "reversible_draft",  # forbidden control field
            }
        )
    with pytest.raises(ValidationError):
        ProposalLine(**{**LINE, "uom_code": "   "})

    xml_missing_uom = (
        f"<Document><DocType>VENDOR_INVOICE</DocType><SupplierTaxId>{SUPPLIER_A}</SupplierTaxId>"
        "<PoNumber>PO-100</PoNumber><DocNumber>DTE-1</DocNumber><Currency>USD</Currency>"
        "<Lines><Line><Sku>SKU-1</Sku><Qty>10</Qty><UnitPriceMinor>100</UnitPriceMinor></Line></Lines></Document>"
    )
    with pytest.raises(FlexibleEdgeRejection) as exc_xml:
        DeterministicXmlParser().parse_dte_xml(xml_missing_uom)
    assert exc_xml.value.code == "MISSING_XML_FIELD"
    with pytest.raises(FlexibleEdgeRejection) as exc_kind:
        DeterministicXmlParser().parse_dte_xml(xml_missing_uom.replace("VENDOR_INVOICE", "CREDIT_NOTE"))
    assert exc_kind.value.code == "UNKNOWN_DOC_TYPE"

    without_uom = {k: v for k, v in LINE.items() if k != "uom_code"}
    transducer = UntrustedTransducerBoundary(lambda _raw: {**INVOICE, "lines": [without_uom]})
    with pytest.raises(FlexibleEdgeRejection) as exc_ai:
        transducer.extract(b"invoice without uom")
    assert exc_ai.value.code == "MISSING_UOM_FAIL_CLOSED"

    s = make_stack(tmp_path)
    try:
        with pytest.raises(SubledgerInvariantError) as exc_sub:
            s["sub"].stage_draft_po_command(
                po_number="PO-100", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "", "10", 100)]
            )
        assert exc_sub.value.code == "MISSING_UOM_FAIL_CLOSED"
    finally:
        close_stack(s)


def test_structured_parser_refuses_dtds_entities_and_malformed_documents() -> None:
    parser = DeterministicXmlParser()
    line = "<Line><Sku>SKU-1</Sku><Qty>1</Qty><Uom>EA</Uom><UnitPriceMinor>{price}</UnitPriceMinor></Line>"
    body = (
        "<Document><DocType>{doc_type}</DocType><SupplierTaxId>76.111.111-1</SupplierTaxId><PoNumber>PO-1</PoNumber>"
        "<DocNumber>DTE-1</DocNumber><Currency>USD</Currency>{lines}</Document>"
    )

    def document(*, doc_type: str = "VENDOR_INVOICE", lines: str | None = None, price: str = "100") -> str:
        return body.format(
            doc_type=doc_type, lines=f"<Lines>{line.format(price=price)}</Lines>" if lines is None else lines
        )

    assert parser.parse_dte_xml(document()).taint == Taint.VERIFIED_DOC
    bomb = '<!DOCTYPE d [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]>' + document()
    refused = {
        bomb: "XML_DTD_FORBIDDEN",
        "<!doctype d>" + document(): "XML_DTD_FORBIDDEN",
        "<Document><DocType>": "INVALID_XML",
        document(doc_type="CREDIT_NOTE"): "UNKNOWN_DOC_TYPE",
        document(lines=""): "MISSING_XML_LINES",
        document(lines="<Lines></Lines>"): "EMPTY_XML_LINES",
        document(price="12.5"): "INVALID_PRICE_MINOR",
        document(price="-1"): "XML_LINE_VALIDATION_FAILED",
        document().replace("<Uom>EA</Uom>", ""): "MISSING_XML_FIELD",
    }
    for raw, expected in refused.items():
        with pytest.raises(FlexibleEdgeRejection) as exc:
            parser.parse_dte_xml(raw)
        assert exc.value.code == expected, raw


def test_blind_count_models_structurally_forbid_manifest_expected_units() -> None:
    secret = b"blind-challenge-secret-123456789"
    challenge = BlindCountChallenge.mint(
        challenge_secret=secret,
        challenge_id="CHAL-01",
        delivery_id="DEL-01",
        bin_location="BIN-A1",
        sku="SKU-1",
        uom_code="EA",
        nonce="0123456789abcdef",
        issued_at_utc=T0,
        expires_at_utc=T0 + timedelta(hours=2),
    )
    assert challenge.verify(secret)
    assert not challenge.model_copy(update={"sku": "SKU-2"}).verify(secret)
    assert "manifest_expected_units" not in challenge.model_dump()

    with pytest.raises(ValidationError):
        BlindCountPayload.model_validate(
            {
                "challenge_id": challenge.challenge_id,
                "challenge_nonce": challenge.nonce,
                "challenge_hmac": challenge.server_hmac,
                "bin_location": "BIN-A1",
                "rf_device_id": "RF-01",
                "counter_badge_id": "OP-01",
                "manifest_expected_units": 100,  # structurally forbidden
                "lines": [{"sku": "SKU-1", "uom_code": "EA", "counted_decimal": "100"}],
            }
        )


def test_charter_tampering_fails_closed_and_ttl_exceeding_120s_rejected(tmp_path: Path) -> None:
    s = make_stack(tmp_path)
    try:
        charter, exec_keys, cfo = s["charter"], s["exec_keys"], s["cfo"]
        assert charter.verify(exec_keys)
        tampered = dataclasses.replace(charter, max_loss_minor=999_999_999)
        assert not tampered.verify(exec_keys)

        staged = s["sub"].stage_draft_po_command(
            po_number="PO-1", supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "10", 1000)]
        )
        with pytest.raises(GovernanceError) as exc_tampered:
            PolicyEvaluator(tampered, exec_keys).evaluate(staged, route_tier="T1", t1_window_exposure_minor=0)
        assert exc_tampered.value.code == "CHARTER_SIGNATURE_INVALID"
        with pytest.raises(GovernanceError) as exc_queue:
            ApprovalQueue(
                s["conn"],
                charter=tampered,
                executive_keys=exec_keys,
                approver_keys=s["approver_keys"],
                autonomy_controller=s["ctrl"],
                clearance_key=CLEARANCE_KEY,
                now_utc=T0,
            )
        assert exc_queue.value.code == "CHARTER_SIGNATURE_INVALID"

        with pytest.raises(GovernanceError) as exc_ttl:
            sign_human_approval(
                approver_keypair=cfo,
                staged=staged,
                charter_hash_sha256=charter.charter_hash(),
                reason_code="TEST_TTL",
                issued_at_utc=T0,
                ttl_seconds=121.0,
            )
        assert exc_ttl.value.code == "TTL_EXCEEDS_120S"
    finally:
        close_stack(s)


def test_approval_window_and_nonce_survive_a_queue_restart(tmp_path: Path) -> None:
    s = make_stack(tmp_path)
    try:
        s["ctrl"].force_degrade_all("TEST: drafts need a human", T0)
        sub, queue, cfo, charter_hash = s["sub"], s["queue"], s["cfo"], s["charter"].charter_hash()

        def stage(po: str):
            return sub.stage_draft_po_command(
                po_number=po, supplier_tax_id=SUPPLIER_A, lines=[("SKU-1", "EA", "10", 1000)]
            )

        def sign(staged, issued_at):
            return sign_human_approval(
                approver_keypair=cfo,
                staged=staged,
                charter_hash_sha256=charter_hash,
                reason_code="APPROVED_ONCE",
                issued_at_utc=issued_at,
                ttl_seconds=60.0,
                nonce="fixed-nonce-0123456789",
            )

        first = stage("PO-1")
        mode, record_id, _ = queue.submit(first, now_utc=T0)
        assert mode == "QUEUED"
        queue.open_for_review(record_id, cfo.principal_id, now_utc=T0)
        proof = sign(first, T0 + timedelta(seconds=6))
        with pytest.raises(GovernanceError) as exc_expired:
            queue.approve_and_build_command(
                record_id,
                auth_proof=proof,
                confirmed_exposure_minor=first.computed_exposure_minor,
                now_utc=T0 + timedelta(seconds=70),
            )
        assert exc_expired.value.code == "APPROVAL_EXPIRED_OR_NOT_YET_VALID"
        command = queue.approve_and_build_command(
            record_id,
            auth_proof=proof,
            confirmed_exposure_minor=first.computed_exposure_minor,
            now_utc=T0 + timedelta(seconds=10),
        )
        assert command.authorization.nonce == "fixed-nonce-0123456789"

        # A brand-new queue on the same database still refuses the consumed nonce.
        restarted = ApprovalQueue(
            s["conn"],
            charter=s["charter"],
            executive_keys=s["exec_keys"],
            approver_keys=s["approver_keys"],
            autonomy_controller=s["ctrl"],
            clearance_key=CLEARANCE_KEY,
            now_utc=T0,
        )
        second = stage("PO-2")
        _, record_2, _ = restarted.submit(second, now_utc=T0 + timedelta(seconds=12))
        restarted.open_for_review(record_2, cfo.principal_id, now_utc=T0 + timedelta(seconds=12))
        with pytest.raises(GovernanceError) as exc_nonce:
            restarted.approve_and_build_command(
                record_2,
                auth_proof=sign(second, T0 + timedelta(seconds=18)),
                confirmed_exposure_minor=second.computed_exposure_minor,
                now_utc=T0 + timedelta(seconds=20),
            )
        assert exc_nonce.value.code == "NONCE_REPLAY_DETECTED"
    finally:
        close_stack(s)
