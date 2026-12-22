"""narvi.wire.v1 — strict pydantic contracts for everything that crosses a seam.

- Money is integer minor units (`*_minor: int`) and quantities are 4-decimal strings validated as
  `Decimal`: no float ever enters a signed payload or a content hash. `line_amount_minor` is the
  one rounding rule.
- `uom_code` is mandatory on every line: a missing unit fails closed.
- Every model is frozen and `extra="forbid"`: a proposal cannot carry a control field
  (`risk_tier`, `exposure`, `approved_by`...), and `Taint` travels on every proposal.
- A site envelope is sealed twice, by the device and then by the gateway, each MAC covering
  every field including the sensor booleans; the server answers with a signed `ServerDisposition`.
- `BlindCountChallenge` and `BlindCountPayload` have no field for an expected quantity.
- A ledger command's content hash covers everything that decides what is written and where it is
  deduplicated; its risk tier is derived from the operation (`derive_risk_tier`).
- Human proofs (approval, veto, unlock, promotion, break-glass) each have their own signing body.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from .crypto import (
    DOMAIN_BLIND_CHALLENGE,
    DOMAIN_SERVER_DISPOSITION,
    DOMAIN_SITE_DEVICE,
    DOMAIN_SITE_GATEWAY,
    compute_domain_hmac,
    verify_domain_hmac,
)

SCHEMA_VERSION = "narvi.wire.v1"
MIN_WEIGHBRIDGE_GRAMS = 1_500_000  # 1,500.00 kg
MAX_WEIGHBRIDGE_GRAMS = 80_000_000  # 80,000.00 kg


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_decimal_str(raw: object, *, allow_zero: bool = False) -> str:
    """Validate and normalize fixed-point decimal string to 4 decimal places. Rejects floats."""
    if isinstance(raw, (bool, float)):
        raise ValueError("FAIL_CLOSED: floats/booleans forbidden on wire quantities; pass exact Decimal or str.")
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid decimal quantity: {raw!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite decimal quantity: {raw!r}")
    if allow_zero:
        if dec < Decimal("0"):
            raise ValueError(f"Quantity must be >= 0, got {dec}")
    else:
        if dec <= Decimal("0"):
            raise ValueError(f"Quantity must be > 0, got {dec}")
    return str(dec.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def parse_decimal(s: str) -> Decimal:
    return Decimal(s)


def line_amount_minor(qty: Decimal, unit_price_minor: int) -> int:
    """The one rounding rule for money: quantity x unit price, half-up to a whole minor unit, per line.

    The subledger, the simulated ERP and the writeback engine all price a line through this
    function, so an amount recomputed at any seam is equal by construction.
    """
    return int((Decimal(unit_price_minor) * qty).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


class Taint(str, Enum):
    UNTRUSTED_AI = "UNTRUSTED_AI"
    VERIFIED_DOC = "VERIFIED_DOC"
    TRUSTED_CORE = "TRUSTED_CORE"


class RiskTier(str, Enum):
    REVERSIBLE_DRAFT = "reversible_draft"
    IRREVERSIBLE = "irreversible"


class DocumentType(str, Enum):
    VENDOR_INVOICE = "VENDOR_INVOICE"


UomCode = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=1, max_length=16)]
NonEmptyId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=64)]
HexSha256 = Annotated[str, StringConstraints(pattern=r"^[a-fA-F0-9]{64}$")]
CurrencyCode = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=3, max_length=3)]


# ---------------------------------------------------------------------------
# Contract A: Flexible Edge -> Rigid Core (Proposals only; never mutations)
# ---------------------------------------------------------------------------


class ProposalLine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    line_no: int = Field(..., ge=1)
    claimed_sku: NonEmptyId
    qty_decimal: str
    uom_code: UomCode
    unit_price_minor: int = Field(..., ge=0)
    source_span: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]
    field_confidence: float = Field(..., ge=0.0, le=1.0)

    @field_validator("qty_decimal", mode="before")
    @classmethod
    def _norm_qty(cls, v: object) -> str:
        return normalize_decimal_str(v, allow_zero=False)


class InboundDocumentProposal(BaseModel):
    """Structured proposal emitted by either the untrusted LLM transducer or deterministic parser.

    Notice what is structurally ABSENT (extra='forbid'):
      - No `risk_tier`
      - No `exposure`
      - No `approved_by`
      - No `partner_id` or bank account overrides
    Any prompt injection trying to smuggle those keys fails Pydantic parsing immediately.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["narvi.wire.v1"] = SCHEMA_VERSION
    proposal_id: NonEmptyId
    taint: Literal[Taint.UNTRUSTED_AI, Taint.VERIFIED_DOC]
    source_sha256: HexSha256
    doc_type: DocumentType
    claimed_supplier_tax_id: NonEmptyId
    claimed_po_number: NonEmptyId
    claimed_doc_number: NonEmptyId
    currency: CurrencyCode
    lines: tuple[ProposalLine, ...] = Field(..., min_length=1)
    abstention_flags: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _unique_line_numbers(self) -> "InboundDocumentProposal":
        nos = [ln.line_no for ln in self.lines]
        if len(nos) != len(set(nos)):
            raise ValueError("Duplicate line_no in proposal lines.")
        return self


# ---------------------------------------------------------------------------
# Contract B: Site (Mellon-style offline edge) -> Server (Kern-style core)
# ---------------------------------------------------------------------------


class BlindCountChallenge(BaseModel):
    """Issued by the server to a handheld terminal BEFORE counting.

    It never contains an expected quantity: that stays in the server's own table.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    challenge_id: NonEmptyId
    delivery_id: NonEmptyId
    bin_location: NonEmptyId
    sku: NonEmptyId
    uom_code: UomCode
    nonce: Annotated[str, StringConstraints(strip_whitespace=True, min_length=16, max_length=64)]
    issued_at_utc: datetime
    expires_at_utc: datetime
    server_hmac: HexSha256

    @field_validator("issued_at_utc", "expires_at_utc", mode="after")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    def signing_body(self) -> dict:
        return {
            "challenge_id": self.challenge_id,
            "delivery_id": self.delivery_id,
            "bin_location": self.bin_location,
            "sku": self.sku,
            "uom_code": self.uom_code,
            "nonce": self.nonce,
            "issued_at_utc": self.issued_at_utc.isoformat(),
            "expires_at_utc": self.expires_at_utc.isoformat(),
        }

    def verify(self, challenge_secret: bytes) -> bool:
        return verify_domain_hmac(challenge_secret, DOMAIN_BLIND_CHALLENGE, self.signing_body(), self.server_hmac)

    @classmethod
    def mint(
        cls,
        *,
        challenge_secret: bytes,
        challenge_id: str,
        delivery_id: str,
        bin_location: str,
        sku: str,
        uom_code: str,
        nonce: str,
        issued_at_utc: datetime,
        expires_at_utc: datetime,
    ) -> "BlindCountChallenge":
        issued = ensure_utc(issued_at_utc)
        expires = ensure_utc(expires_at_utc)
        body = {
            "challenge_id": challenge_id.strip(),
            "delivery_id": delivery_id.strip(),
            "bin_location": bin_location.strip(),
            "sku": sku.strip(),
            "uom_code": uom_code.strip().upper(),
            "nonce": nonce.strip(),
            "issued_at_utc": issued.isoformat(),
            "expires_at_utc": expires.isoformat(),
        }
        sig = compute_domain_hmac(challenge_secret, DOMAIN_BLIND_CHALLENGE, body)
        return cls(
            challenge_id=body["challenge_id"],
            delivery_id=body["delivery_id"],
            bin_location=body["bin_location"],
            sku=body["sku"],
            uom_code=body["uom_code"],
            nonce=body["nonce"],
            issued_at_utc=issued,
            expires_at_utc=expires,
            server_hmac=sig,
        )


class YardTelemetryPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["YARD_TELEMETRY"] = "YARD_TELEMETRY"
    truck_license_plate: Annotated[
        str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=5, max_length=12)
    ]
    carrier_id: NonEmptyId
    geofence_id: NonEmptyId
    is_transponder_active: bool
    optical_plate_scan_match: bool
    scale_weight_grams: int = Field(..., ge=MIN_WEIGHBRIDGE_GRAMS, le=MAX_WEIGHBRIDGE_GRAMS)

    @model_validator(mode="after")
    def _sensor_coherence(self) -> "YardTelemetryPayload":
        if self.is_transponder_active and not self.optical_plate_scan_match:
            raise ValueError("DISCREPANCY: Active RF transponder without optical plate match.")
        return self


class BlindCountLine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sku: NonEmptyId
    uom_code: UomCode
    counted_decimal: str

    @field_validator("counted_decimal", mode="before")
    @classmethod
    def _norm(cls, v: object) -> str:
        return normalize_decimal_str(v, allow_zero=True)


class BlindCountPayload(BaseModel):
    """Physical blind count submitted by floor handheld. Carries NO expected quantity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["BLIND_COUNT"] = "BLIND_COUNT"
    challenge_id: NonEmptyId
    challenge_nonce: Annotated[str, StringConstraints(strip_whitespace=True, min_length=16, max_length=64)]
    challenge_hmac: HexSha256
    bin_location: NonEmptyId
    rf_device_id: NonEmptyId
    counter_badge_id: NonEmptyId
    is_system_stock_revealed: Literal[False] = False
    lines: tuple[BlindCountLine, ...] = Field(..., min_length=1)


class ScrapPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["SCRAP"] = "SCRAP"
    sku: NonEmptyId
    uom_code: UomCode
    units_decimal: str
    scale_measured_grams: int = Field(..., gt=0)
    operator_badge_id: NonEmptyId
    reason_code: Literal["DAMAGED_IN_TRANSIT", "DROPPED_IN_WAREHOUSE", "EXPIRED_LOT", "CONTAMINATION_QA"]
    photo_sha256: HexSha256

    @field_validator("units_decimal", mode="before")
    @classmethod
    def _norm(cls, v: object) -> str:
        return normalize_decimal_str(v, allow_zero=False)


class Return124Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["RETURN_124"] = "RETURN_124"
    sku: NonEmptyId
    uom_code: UomCode
    rejected_decimal: str
    inspector_badge_id: NonEmptyId
    carrier_ack_sha256: HexSha256

    @field_validator("rejected_decimal", mode="before")
    @classmethod
    def _norm(cls, v: object) -> str:
        return normalize_decimal_str(v, allow_zero=False)


class BreakGlassPayload(BaseModel):
    """A supervisor's single-use permit to admit one delivery into a quarantine floor that is full.

    Everything is signed (Ed25519, `DOMAIN_BREAK_GLASS`): the site, the delivery, who pays, why,
    the load and the capacity the supervisor saw, a nonce and a validity window.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    site_id: NonEmptyId
    delivery_id: NonEmptyId
    supervisor_id: NonEmptyId
    cost_center: NonEmptyId
    reason_code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=4, max_length=128)]
    nonce: Annotated[str, StringConstraints(strip_whitespace=True, min_length=16, max_length=64)]
    issued_at_utc: datetime
    expires_at_utc: datetime
    quarantine_load_at_trigger: int = Field(..., ge=0)
    quarantine_capacity: int = Field(..., ge=0)
    supervisor_signature_ed25519: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=64, max_length=128)
    ]

    @field_validator("issued_at_utc", "expires_at_utc", mode="after")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    def signing_body(self) -> dict:
        return {
            "site_id": self.site_id,
            "delivery_id": self.delivery_id,
            "supervisor_id": self.supervisor_id,
            "cost_center": self.cost_center,
            "reason_code": self.reason_code,
            "nonce": self.nonce,
            "issued_at_utc": self.issued_at_utc.isoformat(),
            "expires_at_utc": self.expires_at_utc.isoformat(),
            "quarantine_load_at_trigger": self.quarantine_load_at_trigger,
            "quarantine_capacity": self.quarantine_capacity,
        }


SiteEventPayload = Annotated[
    Union[YardTelemetryPayload, BlindCountPayload, ScrapPayload, Return124Payload],
    Field(discriminator="kind"),
]


class SiteEventType(str, Enum):
    GATE_ARRIVED = "GATE_ARRIVED"
    WEIGHED_IN = "WEIGHED_IN"
    UNLOADING = "UNLOADING"
    BLOCKED_103 = "BLOCKED_103"
    BLIND_COUNT = "BLIND_COUNT"
    SCRAP = "SCRAP"
    RETURN_124 = "RETURN_124"
    DEPART = "DEPART"


_PAYLOAD_KIND_BY_EVENT: dict[SiteEventType, str] = {
    SiteEventType.BLIND_COUNT: "BLIND_COUNT",
    SiteEventType.SCRAP: "SCRAP",
    SiteEventType.RETURN_124: "RETURN_124",
}


def expected_payload_kind(event_type: SiteEventType) -> str:
    """The payload a site event must carry; yard and departure events carry yard telemetry."""
    return _PAYLOAD_KIND_BY_EVENT.get(event_type, "YARD_TELEMETRY")


class SiteToServerEnvelope(BaseModel):
    """One physical site event, sealed twice on its way to the server, each time with its own key and domain.

    1. The handheld or sensor signs it with the device key (`sign_as_device`): no sequence number,
       no offline flag. The site node accepts nothing else.
    2. The site node chains it and seals it with the gateway key (`seal_as_gateway`): it alone sets
       `seq_no >= 1`, `prev_event_hash` and `offline_buffered`. The server accepts nothing else.

    Either MAC covers every field, including the nested sensor booleans.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["narvi.wire.v1"] = SCHEMA_VERSION
    event_id: NonEmptyId
    site_id: NonEmptyId
    delivery_id: NonEmptyId
    po_number: NonEmptyId
    event_type: SiteEventType
    event_ts_utc: datetime
    max_age_seconds: int = Field(default=300, ge=1, le=86400)
    offline_buffered: bool = False
    seq_no: int = Field(default=0, ge=0)
    prev_event_hash: str = ""
    payload: SiteEventPayload
    site_hmac_sha256: HexSha256

    @field_validator("event_ts_utc", mode="after")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    def signing_body(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "site_id": self.site_id,
            "delivery_id": self.delivery_id,
            "po_number": self.po_number,
            "event_type": self.event_type.value,
            "event_ts_utc": self.event_ts_utc.isoformat(),
            "max_age_seconds": self.max_age_seconds,
            "offline_buffered": self.offline_buffered,
            "seq_no": self.seq_no,
            "prev_event_hash": self.prev_event_hash,
            "payload": self.payload.model_dump(mode="json"),
        }

    def verify_device_hmac(self, device_key: bytes) -> bool:
        return verify_domain_hmac(device_key, DOMAIN_SITE_DEVICE, self.signing_body(), self.site_hmac_sha256)

    def verify_gateway_hmac(self, site_gateway_key: bytes) -> bool:
        return verify_domain_hmac(site_gateway_key, DOMAIN_SITE_GATEWAY, self.signing_body(), self.site_hmac_sha256)

    def _sealed(self, key: bytes, domain_tag: str) -> "SiteToServerEnvelope":
        return self.model_copy(update={"site_hmac_sha256": compute_domain_hmac(key, domain_tag, self.signing_body())})

    @classmethod
    def sign_as_device(
        cls,
        *,
        device_key: bytes,
        event_id: str,
        site_id: str,
        delivery_id: str,
        po_number: str,
        event_type: SiteEventType,
        event_ts_utc: datetime,
        payload: SiteEventPayload,
        max_age_seconds: int = 300,
    ) -> "SiteToServerEnvelope":
        """What a handheld or a yard sensor emits: a raw event, outside any chain."""
        raw = cls(
            event_id=event_id,
            site_id=site_id,
            delivery_id=delivery_id,
            po_number=po_number,
            event_type=event_type,
            event_ts_utc=ensure_utc(event_ts_utc),
            max_age_seconds=max_age_seconds,
            payload=payload,
            site_hmac_sha256="0" * 64,
        )
        return raw._sealed(device_key, DOMAIN_SITE_DEVICE)

    @classmethod
    def seal_as_gateway(
        cls,
        *,
        site_gateway_key: bytes,
        source: "SiteToServerEnvelope",
        offline_buffered: bool,
        seq_no: int,
        prev_event_hash: str,
    ) -> "SiteToServerEnvelope":
        """What the site node forwards: the device's event, chained and sealed with the gateway key."""
        if seq_no < 1:
            raise ValueError("A gateway envelope carries seq_no >= 1.")
        chained = source.model_copy(
            update={"offline_buffered": bool(offline_buffered), "seq_no": seq_no, "prev_event_hash": prev_event_hash}
        )
        return chained._sealed(site_gateway_key, DOMAIN_SITE_GATEWAY)


READY_FOR_SERVER_105 = "READY_FOR_SERVER_105"
DISCREPANCY_HOLD = "DISCREPANCY_HOLD"


class ServerDisposition(BaseModel):
    """The server's signed answer to one gateway envelope: what it did with it and what the delivery is now.

    Only this message moves a delivery out of quarantine on the site. The site cannot decide it by
    itself, because it never learns the expected quantity.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    site_id: NonEmptyId
    seq_no: int = Field(..., ge=1)
    event_id: NonEmptyId
    delivery_id: NonEmptyId
    envelope_hash: HexSha256
    outcome: Literal["APPLIED", "REJECTED"]
    reject_code: str | None = None
    delivery_state: Literal["READY_FOR_SERVER_105", "DISCREPANCY_HOLD"] | None = None
    server_hmac: HexSha256

    def signing_body(self) -> dict:
        return {
            "site_id": self.site_id,
            "seq_no": self.seq_no,
            "event_id": self.event_id,
            "delivery_id": self.delivery_id,
            "envelope_hash": self.envelope_hash,
            "outcome": self.outcome,
            "reject_code": self.reject_code,
            "delivery_state": self.delivery_state,
        }

    def verify(self, site_gateway_key: bytes) -> bool:
        return verify_domain_hmac(site_gateway_key, DOMAIN_SERVER_DISPOSITION, self.signing_body(), self.server_hmac)

    @classmethod
    def mint(
        cls,
        *,
        site_gateway_key: bytes,
        site_id: str,
        seq_no: int,
        event_id: str,
        delivery_id: str,
        envelope_hash: str,
        outcome: str,
        reject_code: str | None,
        delivery_state: str | None,
    ) -> "ServerDisposition":
        unsigned = cls(
            site_id=site_id,
            seq_no=seq_no,
            event_id=event_id,
            delivery_id=delivery_id,
            envelope_hash=envelope_hash,
            outcome=outcome,
            reject_code=reject_code,
            delivery_state=delivery_state,
            server_hmac="0" * 64,
        )
        mac = compute_domain_hmac(site_gateway_key, DOMAIN_SERVER_DISPOSITION, unsigned.signing_body())
        return unsigned.model_copy(update={"server_hmac": mac})


# ---------------------------------------------------------------------------
# Contract C: Rigid Core -> External GL / ERP Adapter
# ---------------------------------------------------------------------------

TARGET_SYSTEM = "external_gl"


class LedgerOperation(str, Enum):
    CREATE_DRAFT_PO = "CREATE_DRAFT_PO"
    POST_VENDOR_BILL = "POST_VENDOR_BILL"


_RISK_BY_OPERATION: dict[LedgerOperation, RiskTier] = {
    LedgerOperation.CREATE_DRAFT_PO: RiskTier.REVERSIBLE_DRAFT,
    LedgerOperation.POST_VENDOR_BILL: RiskTier.IRREVERSIBLE,
}


def derive_risk_tier(operation: LedgerOperation) -> RiskTier:
    """The only source of a command's risk tier: the operation itself, never what the command declares."""
    return _RISK_BY_OPERATION[operation]


class CommandLine(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sku: NonEmptyId
    uom_code: UomCode
    qty_decimal: str
    unit_price_minor: int = Field(..., ge=0)

    @field_validator("qty_decimal", mode="before")
    @classmethod
    def _norm(cls, v: object) -> str:
        return normalize_decimal_str(v, allow_zero=False)


ProofNonce = Annotated[str, StringConstraints(strip_whitespace=True, min_length=12, max_length=64)]
ProofSignature = Annotated[str, StringConstraints(strip_whitespace=True, min_length=64, max_length=128)]
ReasonCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=128)]


class AuthorizationProof(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["STANDING_CHARTER", "NAMED_SIGNER_ED25519"]
    charter_hash_sha256: HexSha256
    principal_id: NonEmptyId
    nonce: ProofNonce
    issued_at_utc: datetime
    expires_at_utc: datetime
    signature_ed25519: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=64, max_length=128)] | None
    ) = None
    reason_code: ReasonCode
    sod_override_reason: ReasonCode | None = None

    @field_validator("issued_at_utc", "expires_at_utc", mode="after")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return ensure_utc(v)


def ledger_content_body(
    *,
    operation: LedgerOperation,
    po_number: str,
    supplier_tax_id: str,
    doc_number: str,
    currency: str,
    risk_tier: RiskTier,
    computed_exposure_minor: int,
    erp_external_ref: str,
    source_taint: Taint,
    source_document_sha256: str | None,
    lines: tuple[CommandLine, ...],
    initiator_id: str | None = None,
) -> dict:
    """Every field that decides what gets written, where it is deduplicated and how it is routed.

    The subledger hashes this body when it stages an operation and the writeback engine hashes it
    again from the command it receives; `content_hash_sha256` is what a human approver signs.
    """
    return {
        "target_system": TARGET_SYSTEM,
        "operation": operation.value,
        "po_number": po_number,
        "supplier_tax_id": supplier_tax_id,
        "doc_number": doc_number,
        "currency": currency,
        "risk_tier": risk_tier.value,
        "computed_exposure_minor": computed_exposure_minor,
        "erp_external_ref": erp_external_ref,
        "source_taint": source_taint.value,
        "source_document_sha256": source_document_sha256,
        "initiator_id": initiator_id,
        "lines": [ln.model_dump(mode="json") for ln in lines],
    }


class SignedLedgerCommand(BaseModel):
    """A command cleared by the approval queue. `queue_clearance_mac` is the queue's seal over it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["narvi.wire.v1"] = SCHEMA_VERSION
    idempotency_key: NonEmptyId
    erp_external_ref: NonEmptyId
    target_system: Literal["external_gl"] = TARGET_SYSTEM
    operation: LedgerOperation
    po_number: NonEmptyId
    supplier_tax_id: NonEmptyId
    doc_number: str = ""
    currency: CurrencyCode
    lines: tuple[CommandLine, ...] = Field(..., min_length=1)
    risk_tier: RiskTier
    source_taint: Taint
    initiator_id: NonEmptyId | None = None
    computed_exposure_minor: int = Field(..., ge=0)
    content_hash_sha256: HexSha256
    source_document_sha256: HexSha256 | None = None
    authorization: AuthorizationProof
    queue_record_id: NonEmptyId | None = None
    queue_clearance_mac: HexSha256 | None = None

    def canonical_content_body(self) -> dict:
        return ledger_content_body(
            operation=self.operation,
            po_number=self.po_number,
            supplier_tax_id=self.supplier_tax_id,
            doc_number=self.doc_number,
            currency=self.currency,
            risk_tier=self.risk_tier,
            computed_exposure_minor=self.computed_exposure_minor,
            erp_external_ref=self.erp_external_ref,
            source_taint=self.source_taint,
            source_document_sha256=self.source_document_sha256,
            lines=self.lines,
            initiator_id=self.initiator_id,
        )


# ---------------------------------------------------------------------------
# Signed human proofs other than approvals (each under its own Ed25519 domain)
# ---------------------------------------------------------------------------


class _WindowedProof(BaseModel):
    """Common shape of a single-use, short-lived proof signed by a named principal."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    principal_id: NonEmptyId
    nonce: ProofNonce
    issued_at_utc: datetime
    expires_at_utc: datetime
    reason_code: ReasonCode
    signature_ed25519: ProofSignature

    @field_validator("issued_at_utc", "expires_at_utc", mode="after")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    def _window_body(self) -> dict:
        return {
            "principal_id": self.principal_id,
            "nonce": self.nonce,
            "issued_at_utc": self.issued_at_utc.isoformat(),
            "expires_at_utc": self.expires_at_utc.isoformat(),
            "reason_code": self.reason_code,
        }


class RejectProof(_WindowedProof):
    """Veto of one pending item, signed under `DOMAIN_REJECT`."""

    record_id: NonEmptyId
    idempotency_key: NonEmptyId

    def signing_body(self) -> dict:
        return {"record_id": self.record_id, "idempotency_key": self.idempotency_key, **self._window_body()}


class UnlockProof(_WindowedProof):
    """Release of a reconciliation lock on one purchase order, signed under `DOMAIN_UNLOCK`."""

    po_number: NonEmptyId

    def signing_body(self) -> dict:
        return {"po_number": self.po_number, **self._window_body()}


class PromotionProof(_WindowedProof):
    """Executive re-arm of the autonomy controller, signed under `DOMAIN_PROMOTION`."""

    charter_hash_sha256: HexSha256
    operations: tuple[LedgerOperation, ...] = Field(..., min_length=1)

    def signing_body(self) -> dict:
        return {
            "charter_hash_sha256": self.charter_hash_sha256,
            "operations": sorted(op.value for op in self.operations),
            **self._window_body(),
        }
