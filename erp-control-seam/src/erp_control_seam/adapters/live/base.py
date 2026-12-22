"""What every Level-1 connector does the same way; each ERP module fills in its HTTP dialect.

`create_document`, in order:
  1. the local fence admits the writer or refuses it before anything is sent (STALE_FENCING_TOKEN);
  2. master data must map (vendor, items, currency, the PO where the ERP links bills to it), or
     nothing is sent (MASTER_DATA_UNMAPPED);
  3. an origin already bound, or already found in the ERP under its key, is ORIGIN_ALREADY_EXISTS:
     an earlier write may have landed after its answer was lost;
  4. the intent is written down, then the request is sent;
  5. the answer decides: 2xx -> bound to the new id; 429 -> retried a bounded number of times,
     then ERP_RATE_LIMITED; 401/403 -> ERP_AUTH_REJECTED; other 4xx -> ERP_REJECTED, unless the
     document turns out to be there after all; 408, 5xx, a timeout -> LedgerOutcomeUnknown; a
     connection that was never made -> ERP_UNREACHABLE.

Reads raise `LedgerReadError` when the ERP cannot answer; 404 is "not there". A document is tied to
an origin only through the notebook (`state.ConnectorState`) or a key the ERP itself keeps unique,
and never to two origins; everything else is listed with `origin_ref` None.
"""

from __future__ import annotations

import dataclasses
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, ClassVar, NoReturn

from ...tx import DbTarget
from ...wire import LedgerOperation, SignedLedgerCommand
from ..port import (
    DOC_CANCELLED,
    DOC_POSTED,
    DOC_STAGED,
    EXACT_PARITY,
    LIVE_BILL_STATUSES,
    ConnectorCapabilities,
    LedgerDocument,
    LedgerOutcomeUnknown,
    LedgerReadError,
    ParityPolicy,
    WritebackExecutionError,
)
from .jsonwire import JsonWireError, loads_exact
from .origin import kind_of_origin
from .state import Clock, ConnectorState, Intent, system_clock
from .transport import HttpRequest, HttpResponse, Transport, TransportError

LANDING_STAGED, LANDING_DIRECT = "staged", "direct"
BILL, DRAFT_PO = LedgerOperation.POST_VENDOR_BILL.value, LedgerOperation.CREATE_DRAFT_PO.value
UNLINKED_PO = "UNLINKED"  # the PO number of a bill the ledger ties to no purchase order
MAX_LISTED_DOCUMENTS = 1_000_000  # a listing longer than this is refused: scope it, do not hold it all


_SAFE_ERP_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class ErpReadError(LedgerReadError):
    """A read the ERP did not answer; `status` is its HTTP status, None when no answer came back."""

    def __init__(self, detail: str, *, status: int | None, code: str | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code


def nothing_sent_code(unread: ErpReadError) -> str:
    """The refusal for a create stopped because the ledger could not be read first."""
    if unread.code is not None:
        return unread.code
    if unread.status is None:
        return "ERP_UNREACHABLE"
    if unread.status in (401, 403):
        return "ERP_AUTH_REJECTED"
    return "ERP_RATE_LIMITED" if unread.status == 429 else "ERP_UNREADABLE"


def require_safe_id(external_id: object) -> str:
    """An id from the ERP goes into URL paths: only letters, digits, `_` and `-`, at most 64."""
    if not isinstance(external_id, str) or not _SAFE_ERP_ID.fullmatch(external_id):
        raise ErpReadError(f"The ERP answered an id that cannot go into a path: {str(external_id)[:80]!r}.",
                           status=None, code="ERP_ID_UNSAFE")  # fmt: skip
    return external_id


@dataclass(frozen=True)
class RetryPolicy:
    """How a 429 is retried: `Retry-After` seconds when the ERP sends them, doubling waits when it does not."""

    max_attempts: int = 4
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 30.0
    sleep: Callable[[float], None] = time.sleep

    def __post_init__(self) -> None:
        if self.max_attempts < 1 or self.base_delay_seconds < 0 or self.max_delay_seconds < 0:
            raise ValueError("max_attempts must be >= 1 and delays >= 0.")

    def delay(self, attempt: int, retry_after: str | None) -> float:
        seconds = (retry_after or "").strip()
        if seconds.isascii() and seconds.isdigit():
            return min(float(seconds), self.max_delay_seconds)
        return min(self.base_delay_seconds * 2 ** (attempt - 1), self.max_delay_seconds)


def _frozen(name: str, mapping: Mapping[str, str]) -> Mapping[str, str]:
    values = list(mapping.values())
    if len(values) != len(set(values)):
        raise ValueError(f"{name} maps two keys to one ERP id; a reverse lookup would be ambiguous.")
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class MasterData:
    """The integrator's map from the seam's keys to the ERP's ids. Every map must be one-to-one."""

    vendors: Mapping[str, str]
    items: Mapping[str, str]
    currencies: Mapping[str, str] = field(default_factory=dict)  # empty: the ERP takes the ISO code itself
    purchase_orders: Mapping[str, str] = field(default_factory=dict)  # POs not created through the connector

    def __post_init__(self) -> None:
        for name in ("vendors", "items", "currencies", "purchase_orders"):
            object.__setattr__(self, name, _frozen(name, getattr(self, name)))

    def missing_for(self, cmd: SignedLedgerCommand) -> list[str]:
        missing = [] if cmd.supplier_tax_id in self.vendors else [f"vendor {cmd.supplier_tax_id}"]
        missing += [f"item {line.sku}" for line in cmd.lines if line.sku not in self.items]
        if self.currencies and cmd.currency not in self.currencies:
            missing.append(f"currency {cmd.currency}")
        return missing

    def currency(self, code: str) -> str:
        return self.currencies.get(code, code) if self.currencies else code

    @staticmethod
    def reverse(mapping: Mapping[str, str], erp_id: str | None) -> str | None:
        return next((key for key, value in mapping.items() if value == erp_id), None)


class LiveLedgerConnector:
    """The port over HTTP. A subclass sets `TEMPLATE` and implements the hooks under "the ERP's dialect".

    One thread at a time uses a connector: its notebook's SQLite connection requires it, and so does the
    marker of the create being sent now (`_fresh_send`).
    """

    TEMPLATE: ClassVar[ConnectorCapabilities]

    def __init__(
        self,
        *,
        transport: Transport,
        state: DbTarget | ConnectorState,
        master: MasterData,
        min_recovery_age_seconds: float,
        landing: str = LANDING_STAGED,
        retry: RetryPolicy | None = None,
        parity: ParityPolicy | None = None,
        clock: Clock = system_clock,
    ) -> None:
        self.capabilities = dataclasses.replace(self.TEMPLATE, min_recovery_age_seconds=min_recovery_age_seconds)
        if landing not in (LANDING_STAGED, LANDING_DIRECT):
            raise ValueError(f"landing must be {LANDING_STAGED!r} or {LANDING_DIRECT!r}, got {landing!r}.")
        if landing == LANDING_STAGED and not self.capabilities.supports_bill_staging:
            raise ValueError(f"{self.capabilities.connector} cannot stage a bill; build it with landing='direct'.")
        self.landing = landing
        self.transport = transport
        self.master = master
        self.retry = retry or RetryPolicy()
        self.parity_policy = parity or EXACT_PARITY
        self._owns_state = not isinstance(state, ConnectorState)
        self.state = (
            ConnectorState(state, connector=self.capabilities.connector, clock=clock)
            if self._owns_state
            else state
        )
        self._fresh_send: str | None = None  # the origin whose first create is being sent right now

    def close(self) -> None:
        if self._owns_state:
            self.state.close()

    # -- HTTP ----------------------------------------------------------------------------------------

    def _exchange(self, request: HttpRequest) -> HttpResponse:
        attempt = 1
        while True:
            response = self.transport.send(request)
            if response.status != 429 or attempt >= self.retry.max_attempts:
                return response
            self.retry.sleep(self.retry.delay(attempt, response.header("Retry-After")))
            attempt += 1

    def _write(self, request: HttpRequest, *, gone_is_done: bool = False) -> HttpResponse:
        """Send a write; `gone_is_done` takes a 404 as done (a delete of what is already gone)."""
        what = f"{request.method} {request.path}"
        try:
            response = self._exchange(request)
        except TransportError as failure:
            if not failure.request_sent:
                raise WritebackExecutionError("ERP_UNREACHABLE", f"{what} never left: {failure.detail}") from failure
            raise LedgerOutcomeUnknown(f"{what}: {failure.detail}") from failure
        status = response.status
        if 200 <= status < 300 or (gone_is_done and status == 404):
            return response
        if status == 429:
            detail = f"{what}: still 429 after {self.retry.max_attempts} tries; nothing written."
            raise WritebackExecutionError("ERP_RATE_LIMITED", detail)
        if status in (401, 403):
            raise WritebackExecutionError("ERP_AUTH_REJECTED", f"{what} answered {status}.")
        if 400 <= status < 500 and status != 408:
            detail = f"{what} answered {status} {self._error_code(response)}".strip()
            raise WritebackExecutionError("ERP_REJECTED", detail)
        # 408, 5xx, and anything that is neither a success nor a client error (1xx, 3xx): nobody knows
        raise LedgerOutcomeUnknown(f"{what} answered {status}: the write may or may not have landed.")

    def _read(self, request: HttpRequest) -> HttpResponse | None:
        what = f"{request.method} {request.path}"
        try:
            response = self._exchange(request)
        except TransportError as failure:
            raise ErpReadError(f"{what}: {failure.detail}", status=None) from failure
        if 200 <= response.status < 300:
            return response
        if response.status == 404:
            return None
        detail = f"{what} answered {response.status} {self._error_code(response)}".strip()
        raise ErpReadError(detail, status=response.status)

    @staticmethod
    def _json(response: HttpResponse) -> Any:
        try:
            return loads_exact(response.body)
        except JsonWireError as broken:
            raise LedgerReadError(f"unreadable answer: {broken.code}") from broken

    # -- the port ------------------------------------------------------------------------------------

    def fence_origin(self, origin_ref: str, token: int) -> None:
        self.state.raise_fence(origin_ref, token)

    def create_document(self, cmd: SignedLedgerCommand, *, fencing_token: int) -> str:
        origin, kind = cmd.erp_external_ref, cmd.operation.value
        self.state.admit_writer(origin, fencing_token)
        missing = self.master.missing_for(cmd) + self._missing_links(cmd)
        if missing:
            raise WritebackExecutionError("MASTER_DATA_UNMAPPED", f"Nothing sent; no ERP id for: {', '.join(missing)}.")
        natural_key = self._natural_key(cmd)
        try:
            self._refuse_if_held(origin, kind, natural_key)
        except ErpReadError as unread:
            detail = f"Nothing sent: the ledger could not be read first ({unread})."
            raise WritebackExecutionError(nothing_sent_code(unread), detail) from unread
        self.state.record_intent(Intent(origin, kind, natural_key, cmd.po_number))
        fresh = self.state.mark_sent(origin)
        self._fresh_send = origin if fresh else None
        try:
            external_id = self._send_create(cmd)
        except WritebackExecutionError as refusal:
            self._refused(origin, kind, natural_key, refusal, fresh=fresh)
        finally:
            self._fresh_send = None
        held = self._bind(origin, external_id, kind, "CREATED", cmd.po_number)
        if held != external_id:
            self.state.raise_alert("SECOND_DOCUMENT_FOR_ORIGIN", external_id, f"{origin} is bound to {held}.")
            raise WritebackExecutionError("ORIGIN_ALREADY_EXISTS", f"{origin} is already bound to {held}.")
        self._after_create(cmd, external_id)
        return external_id

    def find_by_origin(self, origin_ref: str) -> LedgerDocument | None:
        binding = self.state.binding(origin_ref)
        if binding is not None:
            return self._bound_document(binding.origin_ref, binding.external_id, binding.doc_kind)
        intent = self.state.intent(origin_ref)
        kind = intent.doc_kind if intent is not None else kind_of_origin(origin_ref).value
        return self._find_and_bind(origin_ref, kind, intent.natural_key if intent is not None else None)

    def posted_bill_documents(self) -> list[LedgerDocument]:
        """Every live bill, the ones this connector bound first, so a second one for an origin sorts after."""
        listed: list[tuple[bool, LedgerDocument]] = []
        for raw in self._list_bills():
            external_id = self._raw_id(raw)
            binding = self.state.binding_of(external_id)
            origin = binding.origin_ref if binding is not None else self._origin_marked_on(raw)
            bound = binding is not None
            if not bound and origin is not None:
                bound = self._bind(origin, external_id, BILL, "MARKED_IN_LEDGER", None) == external_id
            document = self._document(raw, BILL, origin)
            if document["status"] in LIVE_BILL_STATUSES:
                listed.append((not bound, document))
        listed.sort(key=lambda pair: (pair[0], pair[1]["external_id"]))
        return [document for _, document in listed]

    def unlink_draft(self, external_id: str) -> None:
        if self.state.buried(external_id):
            return
        binding = self.state.binding_of(external_id)
        if binding is None:
            raise WritebackExecutionError("UNKNOWN_EXTERNAL_ID", f"{external_id} was not written by this connector.")
        if binding.doc_kind != DRAFT_PO:
            raise WritebackExecutionError("CANNOT_UNLINK_POSTED", f"{external_id} is a bill; it needs a reversal.")
        self._delete_draft(external_id)
        self.state.bury(external_id, binding.origin_ref)

    # -- shared steps --------------------------------------------------------------------------------

    def _bind(self, origin: str, external_id: str, kind: str, how: str, po_number: str | None) -> str:
        """Bind and return the id in force for `origin` (it may be an older one); a draft also links its PO.

        "" means `external_id` is already bound to another origin.
        """
        held = self.state.bind(origin, require_safe_id(external_id), kind, how)
        if held.origin_ref != origin:
            return ""
        if kind == DRAFT_PO and po_number and held.external_id == external_id:
            self.state.link_po(external_id, po_number)
        return held.external_id

    def _refused(
        self, origin: str, kind: str, natural_key: str, refusal: WritebackExecutionError, *, fresh: bool
    ) -> NoReturn:
        """A definite refusal of the create just sent. A 4xx is first checked against the ledger; a refusal
        that stands takes back the sent mark this call set, since that request left nothing behind."""
        try:
            if refusal.code == "ERP_REJECTED":
                self._recheck_after_refusal(origin, kind, natural_key, refusal)
        except WritebackExecutionError as found:
            if fresh and found.code != "ORIGIN_ALREADY_EXISTS":
                self.state.unmark_sent(origin)
            raise
        if fresh:
            self.state.unmark_sent(origin)
        raise refusal

    def _recheck_after_refusal(
        self, origin: str, kind: str, natural_key: str, refusal: WritebackExecutionError
    ) -> None:
        """A 4xx can also mean "that is there already". If the ledger cannot say, nobody knows: unknown outcome."""
        try:
            self._refuse_if_held(origin, kind, natural_key)
        except ErpReadError as unread:
            detail = f"{refusal.code} could not be checked against the ledger ({unread}); the document may be there."
            raise LedgerOutcomeUnknown(detail) from unread

    def _refuse_if_held(self, origin: str, kind: str, natural_key: str) -> None:
        """Refuse a create the ledger already answers: with this origin's own document, or, where the ERP keeps no
        origin key, with a live document under the same natural key that is not this origin's write.

        A live document is not this origin's when it is bound to another origin, when the ERP says this
        connector did not create it, or when no earlier create of this origin went out unrefused. One that
        may still be this origin's write, out of sight of the lookup a moment ago, is looked for once more;
        if it still cannot be taken, nobody can say whether this origin's write is in the ledger.
        """
        if self.state.binding(origin) is not None or self._find_and_bind(origin, kind, natural_key) is not None:
            raise WritebackExecutionError("ORIGIN_ALREADY_EXISTS", f"A document for {origin} is already in the ledger.")
        if self.capabilities.supports_unique_origin_key:
            return
        live = self._live_documents_under_key(origin, kind, natural_key)
        sent_before = self._sent_before(origin)
        perhaps_ours = [eid for eid, ours in live if ours and sent_before and self.state.binding_of(eid) is None]
        taken = [eid for eid, _ in live if eid not in perhaps_ours]
        if taken:
            self.state.raise_alert("DOC_NUMBER_TAKEN_IN_LEDGER", taken[0], f"under the key of {origin}; not its write")
            raise WritebackExecutionError(
                "DOC_NUMBER_TAKEN_IN_LEDGER",
                f"Nothing sent: the ledger already holds {taken[0]} under this vendor and number, and it is not this "
                "origin's write. It is neither adopted nor written twice: a person must say which one stands.",
            )
        if perhaps_ours and self._find_and_bind(origin, kind, natural_key) is not None:
            raise WritebackExecutionError("ORIGIN_ALREADY_EXISTS", f"A document for {origin} is already in the ledger.")
        if perhaps_ours:
            raise LedgerOutcomeUnknown(
                f"{perhaps_ours[0]} under the key of {origin} may be its earlier write and cannot be taken for it yet."
            )

    def _sent_before(self, origin: str) -> bool:
        """A create of this origin went out unrefused before the one this call may be sending now."""
        intent = self.state.intent(origin)
        return intent is not None and intent.sent and self._fresh_send != origin

    def _adoptable(self, origin: str, kind: str, natural_key: str) -> bool:
        """Whether a document found under the natural key may be taken for this origin's own write.

        Only if a create for this origin went out before the one running now and was not refused, and no
        other origin's create went out under the same key. Two that did make nobody able to say whose the
        document is: a read that cannot answer, never "not there".
        """
        if not self._sent_before(origin):
            return False
        owners = [other.origin_ref for other in self.state.intents_with_natural_key(kind, natural_key)]
        if owners == [origin]:
            return True
        raise ErpReadError(
            f"{len(owners)} creates were sent under the key of {origin}; nobody can say whose document it is.",
            status=None,
            code="ORIGIN_KEY_AMBIGUOUS",
        )

    def _find_and_bind(self, origin: str, kind: str, natural_key: str | None) -> LedgerDocument | None:
        found = self._lookup_unbound(origin, kind, natural_key)
        if found is None:
            return None
        external_id, raw = found
        document = self._document(raw, kind, origin)
        held = self._bind(origin, external_id, kind, "FOUND_IN_LEDGER", document["po_number"])
        if held == external_id:
            return document
        if held:
            return self._bound_document(origin, held, kind)
        self.state.raise_alert("ORIGIN_KEY_HELD_BY_ANOTHER", external_id, f"found under the key of {origin}")
        raise ErpReadError(
            f"{external_id} answers to the key of {origin} but is bound to another origin; nobody can say whose it is.",
            status=None,
            code="ORIGIN_KEY_HELD_BY_ANOTHER",
        )

    def _bound_document(self, origin: str, external_id: str, kind: str) -> LedgerDocument | None:
        if self.state.buried(external_id):
            intent = self.state.intent(origin)
            return LedgerDocument(
                external_id=external_id,
                origin_ref=origin,
                doc_kind=kind,
                po_number=intent.po_number if intent is not None else "",
                supplier_tax_id="",
                amount_minor=0,
                currency="",
                status=DOC_CANCELLED,
            )
        raw = self._get(kind, external_id)
        return None if raw is None else self._document(raw, kind, origin)

    def _after_create(self, cmd: SignedLedgerCommand, external_id: str) -> None:
        """Read the new bill back: record its tax if it is posted, and say so if it posted when asked to stage."""
        if cmd.operation != LedgerOperation.POST_VENDOR_BILL:
            return
        try:
            raw = self._get(BILL, external_id)
        except LedgerReadError as unread:
            self.state.raise_alert("READ_BACK_FAILED", external_id, str(unread))
            return
        if raw is None:
            self.state.raise_alert("READ_BACK_FAILED", external_id, "the new bill was not found right after creation")
            return
        document = self._document(raw, BILL, cmd.erp_external_ref)
        if self.landing == LANDING_STAGED and document["status"] == DOC_POSTED:
            self.state.raise_alert("BILL_POSTED_NOT_STAGED", external_id, "asked to stage it; the ledger posted it")

    def _assemble(
        self,
        *,
        external_id: str,
        origin: str | None,
        kind: str,
        po_number: str,
        supplier_tax_id: str,
        currency: str,
        net_minor: int,
        status: str,
        tax_minor: int | None = None,
        gross_minor: int | None = None,
    ) -> LedgerDocument:
        document = LedgerDocument(
            external_id=external_id,
            origin_ref=origin,
            doc_kind=kind,
            po_number=po_number,
            supplier_tax_id=supplier_tax_id,
            amount_minor=net_minor,
            currency=currency,
            status=status,
        )
        if tax_minor is not None and gross_minor is not None:
            document["tax_amount_minor"] = tax_minor
            document["gross_amount_minor"] = gross_minor
            if kind == BILL and status == DOC_POSTED:
                document["tax_baseline_minor"] = self.state.tax_baseline(external_id, tax_minor, gross_minor)
        return document

    def _missing_links(self, cmd: SignedLedgerCommand) -> list[str]:
        """What else must map before a write; by default, nothing."""
        del cmd
        return []

    def _origin_by_natural_key(self, kind: str, natural_key: str) -> str | None:
        """For an ERP with no origin key: the one origin whose create went out under this natural key.

        A document found under it is this connector's own write, landed after its answer was lost. An
        intent whose create was refused, or never sent, does not count. None when no sent intent carries
        the key, or when more than one does: then nobody can say whose it is, and the document is listed
        as an orphan.
        """
        intents = self.state.intents_with_natural_key(kind, natural_key)
        return intents[0].origin_ref if len(intents) == 1 else None

    @staticmethod
    def bill_status(*, posted: bool, voided: bool = False, rejected: bool = False) -> str:
        if voided:
            return "VOIDED"
        if rejected:
            return "REJECTED"
        return DOC_POSTED if posted else DOC_STAGED

    # -- the ERP's dialect: every connector implements these -------------------------------------------

    def _natural_key(self, cmd: SignedLedgerCommand) -> str:
        raise NotImplementedError

    def _send_create(self, cmd: SignedLedgerCommand) -> str:
        raise NotImplementedError

    def _get(self, kind: str, external_id: str) -> dict | None:
        raise NotImplementedError

    def _lookup_unbound(self, origin: str, kind: str, natural_key: str | None) -> tuple[str, dict] | None:
        """This origin's own document, if one landed. Where the ERP keeps no origin key, a document found under
        the natural key is returned only when `_adoptable` says it may be this origin's."""
        raise NotImplementedError

    def _live_documents_under_key(self, origin: str, kind: str, natural_key: str) -> list[tuple[str, bool]]:
        """Where the ERP keeps no origin key: every live document under this natural key, whoever wrote it, with
        whether it may be this connector's write for `origin` (False when the ERP shows it is not)."""
        raise NotImplementedError

    def _list_bills(self) -> list[dict]:
        raise NotImplementedError

    def _document(self, raw: dict, kind: str, origin: str | None) -> LedgerDocument:
        raise NotImplementedError

    def _delete_draft(self, external_id: str) -> None:
        raise NotImplementedError

    def _raw_id(self, raw: dict) -> str:
        raise NotImplementedError

    def _origin_marked_on(self, raw: dict) -> str | None:
        """The origin the ERP document itself carries, where the ERP keeps such a key; by default, none."""
        del raw
        return None

    def _error_code(self, response: HttpResponse) -> str:
        del response
        return ""
