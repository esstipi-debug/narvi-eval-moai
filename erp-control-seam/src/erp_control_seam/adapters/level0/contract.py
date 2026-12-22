"""What a Level-0 normalizer takes and what it refuses.

A normalizer reads the exports an ERP produces (CSV or JSON; Excel is refused, because its numeric
cells arrive as binary floats) and writes them into the canonical schema. It never fills a gap:

  - a row it cannot read exactly is kept as a rejection, in scope, never dropped or rounded;
  - an export missing a column the assertions need stops the run (`Level0Error`);
  - an export that was not provided at all is recorded as absent, so an assertion that needs it
    answers NOT_EVALUABLE instead of "no violations".

Four exports are documents (orders, receipts, bills, adjustments). The fifth, the agreed prices, is a
reference: one price agreed with one vendor for one item, in force from one day to another. Where the
ERP keeps none, the client fills `AGREED_PRICES_TEMPLATE` from its contracts.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from ..money import MoneyError, currency_exponent

PO_LINES, RECEIPT_LINES, BILL_LINES, ADJUSTMENT_LINES = "po_lines", "receipt_lines", "bill_lines", "adjustment_lines"
AGREED_PRICES, APPROVAL_STEPS = "agreed_prices", "approval_steps"
SOURCE_KINDS = (PO_LINES, RECEIPT_LINES, BILL_LINES, ADJUSTMENT_LINES, AGREED_PRICES, APPROVAL_STEPS)
DATE_FORMATS = ("ISO", "MDY", "DMY")
STEP_CLASS_APPROVAL_QUEUE = "APPROVAL_QUEUE"
STEP_CLASS_HANDOFF_WAIT = "HANDOFF_WAIT"
STEP_CLASS_CONTRACTUAL_TERM = "CONTRACTUAL_TERM"
STEP_CLASS_SYSTEM_PAUSE = "SYSTEM_PAUSE"
STEP_CLASSES = (
    STEP_CLASS_APPROVAL_QUEUE,
    STEP_CLASS_HANDOFF_WAIT,
    STEP_CLASS_CONTRACTUAL_TERM,
    STEP_CLASS_SYSTEM_PAUSE,
)
# The generic agreed-price file, for an ERP that keeps no agreed purchase prices (docs/connectors/SOURCES.md):
# field -> column. The vendor and the item are written exactly as the PO export writes them, or nothing joins.
AGREED_PRICES_TEMPLATE = {
    "agreement_key": "agreement", "vendor_key": "vendor", "sku": "sku", "unit_price_e6": "unit_price",
    "currency": "currency", "valid_from": "valid_from", "valid_to": "valid_to",
}  # fmt: skip
# Generic workflow-transition / approval-step template for P2P_9_APPROVAL_LATENCY and working-capital valuation.
APPROVAL_STEPS_TEMPLATE = {
    "step_key": "step_id", "po_key": "po_key", "sku": "sku", "step_class": "step_class",
    "started_at_utc": "started_at_utc", "ended_at_utc": "ended_at_utc",
    "actor_key": "actor", "calendar": "calendar",
}  # fmt: skip


class Level0Error(Exception):
    """The run cannot go on: a source is unreadable or misses a column the assertions need."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Level0Sources:
    """The exports for one run; any of them may be absent, and absence is recorded, not assumed empty."""

    po_lines: Path | None = None
    receipt_lines: Path | None = None
    bill_lines: Path | None = None
    adjustment_lines: Path | None = None
    agreed_prices: Path | None = None
    approval_steps: Path | None = None

    def provided(self) -> dict[str, Path]:
        return {kind: Path(path) for kind in SOURCE_KINDS if (path := getattr(self, kind)) is not None}


MIN_SALT_BYTES, MIN_SALT_DISTINCT_BYTES = 16, 8


@dataclass(frozen=True)
class Level0Options:
    """How to read this ERP's exports.

    `date_format` must be declared: 03/04/2026 is the 4th of March in a US account and the 3rd of
    April in a UK or Australian one, and nothing in the file says which.

    Names are never stored. When the vendor column holds names (`vendor_column_holds="name"`), or the
    column of who posted an adjustment holds people's names (`person_column_holds="name"`), each is
    replaced by a keyed hash made with `vendor_salt`, a secret of at least 16 bytes. An id is kept as
    written. What else an export carries (reasons, site codes, invoice numbers) is stored as written:
    the canonical database is for a local audit, not for sharing.

    `home_currency`, when declared, is the currency of a row whose currency cell is blank, and of
    every row of an export with no currency column (a single-currency company). Without it, a blank
    is a missing currency and the row is rejected, in scope.
    """

    date_format: str
    vendor_column_holds: str = "id"  # "id" or "name"
    vendor_salt: bytes | None = None
    column_overrides: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    person_column_holds: str = "id"  # "id" or "name"
    home_currency: str | None = None

    def __post_init__(self) -> None:
        if self.date_format not in DATE_FORMATS:
            raise Level0Error("DATE_FORMAT_UNDECLARED", f"date_format must be one of {DATE_FORMATS}.")
        if self.vendor_column_holds not in ("id", "name") or self.person_column_holds not in ("id", "name"):
            raise Level0Error(
                "VENDOR_KEYING_UNKNOWN", "vendor_column_holds and person_column_holds are each 'id' or 'name'."
            )
        if "name" in (self.vendor_column_holds, self.person_column_holds) and not _strong(self.vendor_salt):
            raise Level0Error(
                "ANONYMIZATION_SALT_REQUIRED",
                f"Names are hashed with a secret salt of at least {MIN_SALT_BYTES} bytes, "
                f"{MIN_SALT_DISTINCT_BYTES} of them different.",
            )
        unknown = sorted(set(self.column_overrides) - set(SOURCE_KINDS))
        if unknown:
            raise Level0Error("UNKNOWN_SOURCE_KIND", f"column_overrides names unknown sources: {unknown}.")
        if self.home_currency is not None:
            try:
                currency_exponent(self.home_currency)
            except MoneyError as unknown_code:
                raise Level0Error("HOME_CURRENCY_UNKNOWN", unknown_code.detail) from unknown_code
            object.__setattr__(self, "home_currency", self.home_currency.strip().upper())


def _strong(salt: bytes | None) -> bool:
    return isinstance(salt, bytes) and len(salt) >= MIN_SALT_BYTES and len(set(salt)) >= MIN_SALT_DISTINCT_BYTES


@dataclass(frozen=True)
class NormalizationReport:
    """What one run read: accepted rows and rejections per source, and which sources were provided."""

    erp: str
    provided: tuple[str, ...]
    accepted: Mapping[str, int]
    rejected: Mapping[str, int]
