"""The port the control plane writes an external ledger through, and the conduct it relies on.

`ExternalLedgerPort` is everything `ControlPlaneCoordinator`, `IdempotentWritebackEngine`,
`BidirectionalReconciler`, `ledger_parity` and `OperationalSubledger.unlock_po` ask of a ledger:

  find_by_origin(origin_ref)           the document written for one origin, or None
  posted_bill_documents()              every live vendor bill, one row per document
  fence_origin(origin_ref, token)      from now on, refuse writes for that origin older than `token`
  create_document(cmd, fencing_token)  write the command's document, once per origin; returns its id
  unlink_draft(external_id)            cancel a draft purchase order; doing it twice is not an error

plus `capabilities`: what this ledger can and cannot guarantee.

What the coordinator relies on beyond the signatures. `tests/test_connector_contract.py` asserts it
for every ledger:

  1. `WritebackExecutionError` out of `create_document` means the ledger did NOT write. The one
     exception is ORIGIN_ALREADY_EXISTS: a document for that origin is already there and
     `find_by_origin` returns it. On any other code the coordinator gives the reservation back.
  2. Any other exception out of `create_document` means nobody knows whether the write landed.
     `LedgerOutcomeUnknown` says so explicitly. The item stays in flight until recovery looks again.
  3. A read that cannot be answered raises `LedgerReadError`; it never answers None or an empty list.
  4. `posted_bill_documents` reports at most one document per `origin_ref`. A document the ledger
     cannot tie to exactly one origin is reported with `origin_ref` None, so reconciliation treats
     it as an orphan.
  5. Without native fencing (`capabilities.supports_native_fencing` False) a write that already left
     cannot be stopped by `fence_origin`: it may land after recovery gave it up. `known_gaps` says so,
     and reconciliation reports what lands.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, fields
from typing import TYPE_CHECKING, NotRequired, Protocol, TypedDict, runtime_checkable

if TYPE_CHECKING:
    from ..wire import SignedLedgerCommand

DOC_DRAFT, DOC_POSTED, DOC_CANCELLED = "DRAFT", "POSTED", "CANCELLED"
DOC_STAGED = "STAGED"  # a bill written to the ledger and waiting for approval there; it counts as written
LIVE_BILL_STATUSES = frozenset({DOC_POSTED, DOC_STAGED})

VERIFICATION_LEVELS = ("reference-double", "contract-mock", "sandbox", "production")
_GAP = re.compile(r"[A-Z][A-Z0-9_]{2,63}: \S.*")


class WritebackExecutionError(Exception):
    """The ledger, or the gate in front of it, refused for certain: nothing was written."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class LedgerOutcomeUnknown(RuntimeError):
    """The write may or may not have landed: a timeout, a dropped connection, a server error."""


class LedgerReadError(RuntimeError):
    """The ledger could not be read; the caller must not take this as 'nothing there'."""


class LedgerDocument(TypedDict):
    """One document as the ledger holds it. `amount_minor` is net of tax: the amount the seam signs.

    A ledger that computes tax also reports `tax_amount_minor` and `gross_amount_minor` (gross must be
    net + tax), and `tax_baseline_minor`: the tax the bill showed the first time it was read as
    posted. Reconciliation reports a gross that does not add up and a tax edited since that read.
    """

    external_id: str
    origin_ref: str | None
    doc_kind: str
    po_number: str
    supplier_tax_id: str
    amount_minor: int
    currency: str
    status: str
    tax_amount_minor: NotRequired[int]
    gross_amount_minor: NotRequired[int]
    tax_baseline_minor: NotRequired[int]


@dataclass(frozen=True)
class ParityPolicy:
    """How far a ledger's net may sit from the subledger's before it is a difference, in minor units.

    0, the default, is exact. A difference within the tolerance is still reported, as a
    ROUNDING_TOLERATED finding that does not lock: it is allowed, never dropped. A ledger carries its
    policy as `parity_policy`, so reconciliation and the signed unlock judge by the same one.
    """

    net_tolerance_minor: int = 0

    def __post_init__(self) -> None:
        tolerance = self.net_tolerance_minor
        if isinstance(tolerance, bool) or not isinstance(tolerance, int) or tolerance < 0:
            raise ValueError(f"net_tolerance_minor must be a whole number of minor units >= 0, got {tolerance!r}.")


EXACT_PARITY = ParityPolicy()


def _lacking(caps: ConnectorCapabilities) -> dict[str, bool]:
    """For each guarantee a ledger may lack, the gap code it must then declare, and whether it lacks it."""
    return {
        "NO_NATIVE_FENCING": not caps.supports_native_fencing,
        "NO_UNIQUE_ORIGIN_KEY": not caps.supports_unique_origin_key,
        "NO_BILL_STAGING": not caps.supports_bill_staging,
        "NO_NATIVE_PO_LINK": not caps.supports_native_po_link,
        "NO_DRAFT_DELETE": not caps.supports_draft_delete,
        "NO_VERSION_CHECK_ON_DELETE": caps.supports_draft_delete and not caps.supports_optimistic_etag,
        "NOT_RUN_AGAINST_A_LIVE_LEDGER": caps.verification in ("reference-double", "contract-mock"),
    }


def _seconds(value: object) -> bool:
    """A finite, non-negative number of seconds (a bool is not one)."""
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) and value >= 0


@dataclass(frozen=True)
class ConnectorCapabilities:
    """What a ledger guarantees, and in `known_gaps` ("CODE: what stays open, and what detects it") what it does not.

    A missing guarantee without its gap is refused at construction, so a connector cannot claim by
    silence what it does not do. `processing_ceiling_seconds` is the longest the ERP's documentation
    says it may still be running a request (None where it says nothing); the recovery age must exceed it.
    """

    connector: str
    verification: str
    supports_native_fencing: bool
    supports_unique_origin_key: bool
    supports_retry_idempotency_key: bool
    supports_optimistic_etag: bool
    supports_draft_delete: bool
    supports_bill_staging: bool
    supports_native_po_link: bool
    tax_and_rounding_model: str
    min_recovery_age_seconds: float
    known_gaps: tuple[str, ...]
    processing_ceiling_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.verification not in VERIFICATION_LEVELS:
            raise ValueError(f"verification must be one of {VERIFICATION_LEVELS}, got {self.verification!r}.")
        if not self.connector.strip() or not self.tax_and_rounding_model.strip():
            raise ValueError("connector and tax_and_rounding_model must be named.")
        flags = {item.name: getattr(self, item.name) for item in fields(self) if item.name.startswith("supports_")}
        not_bool = sorted(name for name, value in flags.items() if not isinstance(value, bool))
        if not_bool:
            raise ValueError(f"supports_* flags must be True or False: {not_bool}.")
        self._check_recovery_age()
        self._check_gaps()

    def _check_recovery_age(self) -> None:
        age, ceiling = self.min_recovery_age_seconds, self.processing_ceiling_seconds
        if not _seconds(age):
            raise ValueError(f"min_recovery_age_seconds must be a finite number >= 0, got {age!r}.")
        if not self.supports_native_fencing and age <= 0:
            raise ValueError(
                "min_recovery_age_seconds must be above 0 without native fencing: before that age a write the "
                "ledger is still processing can land after recovery gave it up."
            )
        if ceiling is not None and (not _seconds(ceiling) or ceiling == 0):
            raise ValueError(f"processing_ceiling_seconds must be a finite number above 0, or None; got {ceiling!r}.")
        if ceiling is not None and age <= ceiling:
            raise ValueError(
                f"min_recovery_age_seconds must be above {ceiling:g} s, the processing ceiling {self.connector} "
                f"documents: until then a write it is still running can land after recovery gave it up; got {age!r}."
            )

    def _check_gaps(self) -> None:
        malformed = [gap for gap in self.known_gaps if not _GAP.fullmatch(gap)]
        if malformed:
            raise ValueError(f"known_gaps must read 'CODE: text'; malformed: {malformed}.")
        declared = [gap.split(":", 1)[0] for gap in self.known_gaps]
        if len(declared) != len(set(declared)):
            raise ValueError(f"known_gaps repeats a code: {sorted(declared)}.")
        lacking = _lacking(self)
        undeclared = {code for code, missing in lacking.items() if missing} - set(declared)
        if undeclared:
            raise ValueError(f"{self.connector}: each missing guarantee needs its gap: {sorted(undeclared)}.")
        contradicted = {code for code, missing in lacking.items() if not missing} & set(declared)
        if contradicted:
            raise ValueError(f"{self.connector}: a declared gap contradicts a guarantee: {sorted(contradicted)}.")

    def gap_codes(self) -> tuple[str, ...]:
        return tuple(gap.split(":", 1)[0] for gap in self.known_gaps)


@runtime_checkable
class LedgerReader(Protocol):
    """What reconciliation needs: the reads, never a write."""

    def find_by_origin(self, origin_ref: str) -> LedgerDocument | None: ...

    def posted_bill_documents(self) -> list[LedgerDocument]: ...


@runtime_checkable
class ExternalLedgerPort(LedgerReader, Protocol):
    """The whole port; see the module docstring for the conduct behind each call."""

    capabilities: ConnectorCapabilities

    def fence_origin(self, origin_ref: str, token: int) -> None: ...

    def create_document(self, cmd: SignedLedgerCommand, *, fencing_token: int) -> str: ...

    def unlink_draft(self, external_id: str) -> None: ...
