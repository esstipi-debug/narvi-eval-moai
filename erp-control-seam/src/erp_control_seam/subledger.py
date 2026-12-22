"""Rigid server core: master catalog, purchase-order anchor, physical movements and vendor bills.

Purchase-order anchor
  A PO has a header (`DRAFT -> OPEN -> CLOSED`, or `CANCELLED`) and lines that are inserted once
  and never overwritten. It opens when its draft command is applied in the ERP, closes when every
  line is fully billed, and is cancelled when its draft is rolled back. Only an OPEN PO takes
  receipts or bills.

Mass conservation, checked inline on every movement and every bill:
      103_net <= ordered_qty * (1 + over_delivery_tolerance)
      (105 - 106) + (124 - 125) <= (103 - 104)
      (122 - 123) <= (105 - 106)
      billed_qty <= (105 - 106) - (122 - 123)        and        billed_qty <= ordered_qty * (1 + tolerance)
  Bill quantities are summed per SKU over the whole invoice before they are compared.

3-way match (PO, verified receipt, vendor invoice) also binds supplier, currency, unit of
measure and unit price; a PO priced at zero accepts only a zero-priced invoice line.

Reconciliation locks are append-only events (`LOCKED` / `UNLOCKED`); the state in force is the last one.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from .charter import SignedCharter
from .crypto import PublicKeyRegistry
from .ledger_parity import ledger_findings
from .ledger_types import (
    BILL_ABORTED,
    BILL_PENDING_POST,
    BILL_POSTED,
    PO_CANCELLED,
    PO_CANCELLING,
    PO_CLOSED,
    PO_DRAFT,
    PO_OPEN,
    BillDocument,
    MasterCatalog,
    PoLineRecord,
    SkuMaster,
    StagedOperationProposal,
    SubledgerInvariantError,
    build_staged,
    qty_by_sku,
)
from .migrations import MigrationRunner
from .po_locks import ReconciliationLocks
from .site_ingest import SiteReceivingDesk
from .subledger_schema import MOVEMENTS
from .tx import DbTarget, closing_on_error, open_wal, sqlite_tx
from .wire import (
    BlindCountChallenge,
    CommandLine,
    InboundDocumentProposal,
    LedgerOperation,
    ProposalLine,
    ServerDisposition,
    SiteToServerEnvelope,
    Taint,
    UnlockProof,
    ensure_utc,
    line_amount_minor,
    normalize_decimal_str,
    parse_decimal,
)

__all__ = [
    "BILL_ABORTED",
    "BILL_PENDING_POST",
    "BILL_POSTED",
    "PO_CANCELLED",
    "PO_CANCELLING",
    "PO_CLOSED",
    "PO_DRAFT",
    "PO_OPEN",
    "BillDocument",
    "MasterCatalog",
    "OperationalSubledger",
    "PoLineRecord",
    "SkuMaster",
    "StagedOperationProposal",
    "SubledgerInvariantError",
]

if TYPE_CHECKING:
    from .adapters.port import LedgerReader


class OperationalSubledger:
    """SQLite operational subledger: PO anchor, 103/105/124/122 movements, vendor bills and locks."""

    def __init__(
        self,
        db: DbTarget,
        *,
        catalog: MasterCatalog,
        site_gateway_key: bytes,
        challenge_secret: bytes,
        price_tolerance_pct: Decimal = Decimal("0.02"),
        over_delivery_tolerance_pct: Decimal = Decimal("0"),
        blind_count_tolerance_pct: Decimal = Decimal("0"),
    ) -> None:
        self._conn, self._owns_conn = open_wal(db)
        self.catalog = catalog
        self.price_tolerance_pct = price_tolerance_pct
        self.over_delivery_tolerance_pct = over_delivery_tolerance_pct
        with closing_on_error(self):
            MigrationRunner(self._conn).upgrade()
            self._locks = ReconciliationLocks(self._conn)
            self._site_desk = SiteReceivingDesk(
                self,
                site_gateway_key=site_gateway_key,
                challenge_secret=challenge_secret,
                count_tolerance_pct=blind_count_tolerance_pct,
            )

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        if self._owns_conn:
            self._conn.close()

    # -- purchase-order anchor ---------------------------------------------------

    def _master(self, sku: str) -> SkuMaster:
        master = self.catalog.get_sku(sku)
        if master is None:
            raise SubledgerInvariantError("UNKNOWN_SKU", f"SKU {sku!r} not in MasterCatalog.")
        return master

    def _ensure_draft_header(self, po_number: str, supplier_tax_id: str, currency: str) -> None:
        row = self._conn.execute(
            "SELECT supplier_tax_id, currency, status FROM purchase_order_headers WHERE po_number = ?", (po_number,)
        ).fetchone()
        if row is None:
            self._conn.execute(
                "INSERT INTO purchase_order_headers (po_number, supplier_tax_id, currency, status) VALUES (?, ?, ?, ?)",
                (po_number, supplier_tax_id, currency, PO_DRAFT),
            )
            return
        if (row[0], row[1]) != (supplier_tax_id, currency):
            raise SubledgerInvariantError(
                "PO_HEADER_MISMATCH", f"PO {po_number} belongs to supplier {row[0]} in {row[1]}."
            )
        if row[2] != PO_DRAFT:
            raise SubledgerInvariantError("PO_NOT_DRAFT", f"PO {po_number} is {row[2]}; its lines are frozen.")

    def register_po_line(
        self,
        *,
        po_number: str,
        supplier_tax_id: str,
        sku: str,
        uom_code: str,
        ordered_qty: str | Decimal,
        unit_price_minor: int,
        currency: str = "USD",
    ) -> None:
        """Insert one PO line, once. An existing (po_number, sku) is never overwritten."""
        master = self._master(sku)
        if master.uom_code != uom_code.upper():
            raise SubledgerInvariantError(
                "UOM_MASTER_MISMATCH", f"PO line UoM {uom_code!r} != MasterCatalog UoM {master.uom_code!r} for {sku}."
            )
        if not self.catalog.has_supplier(supplier_tax_id):
            raise SubledgerInvariantError("UNKNOWN_SUPPLIER", f"Supplier {supplier_tax_id!r} not in MasterCatalog.")
        if isinstance(unit_price_minor, bool) or not isinstance(unit_price_minor, int) or unit_price_minor < 0:
            raise SubledgerInvariantError("INVALID_UNIT_PRICE", "unit_price_minor is a non-negative integer.")
        qty_str = normalize_decimal_str(ordered_qty, allow_zero=False)
        with sqlite_tx(self._conn):
            self._ensure_draft_header(po_number, supplier_tax_id, currency.upper())
            try:
                self._conn.execute(
                    "INSERT INTO purchase_orders (po_number, sku, uom_code, ordered_qty, unit_price_minor) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (po_number, sku, master.uom_code, qty_str, unit_price_minor),
                )
            except sqlite3.IntegrityError as error:
                raise SubledgerInvariantError(
                    "PO_LINE_ALREADY_EXISTS", f"PO {po_number} already has a line for {sku}; lines are immutable."
                ) from error

    def get_po_line(self, po_number: str, sku: str) -> PoLineRecord | None:
        row = self._conn.execute(
            "SELECT l.po_number, h.supplier_tax_id, l.sku, l.uom_code, l.ordered_qty, l.unit_price_minor, h.currency "
            "FROM purchase_orders l JOIN purchase_order_headers h ON h.po_number = l.po_number "
            "WHERE l.po_number = ? AND l.sku = ?",
            (po_number, sku),
        ).fetchone()
        if row is None:
            return None
        return PoLineRecord(
            po_number=row[0],
            supplier_tax_id=row[1],
            sku=row[2],
            uom_code=row[3],
            ordered_qty=Decimal(row[4]),
            unit_price_minor=int(row[5]),
            currency=row[6],
        )

    def _po_line(self, po_number: str, sku: str) -> PoLineRecord:
        line = self.get_po_line(po_number, sku)
        if line is None:
            raise SubledgerInvariantError("UNKNOWN_PO_LINE", f"PO {po_number} has no line for SKU {sku}.")
        return line

    def get_po_status(self, po_number: str) -> str | None:
        row = self._conn.execute(
            "SELECT status FROM purchase_order_headers WHERE po_number = ?", (po_number,)
        ).fetchone()
        return None if row is None else str(row[0])

    def _require_open(self, po_number: str) -> None:
        status = self.get_po_status(po_number)
        if status != PO_OPEN:
            raise SubledgerInvariantError("PO_NOT_OPEN", f"PO {po_number} is {status}; only an OPEN PO moves.")

    def mark_po_open(self, po_number: str, *, erp_external_id: str) -> None:
        """DRAFT -> OPEN, once the PO's draft command exists in the ERP. Repeating it is harmless."""
        with sqlite_tx(self._conn):
            row = self._conn.execute(
                "SELECT status, erp_external_id FROM purchase_order_headers WHERE po_number = ?", (po_number,)
            ).fetchone()
            if row is None:
                raise SubledgerInvariantError("UNKNOWN_PO", f"PO {po_number} is not registered.")
            if (row[0], row[1]) == (PO_OPEN, erp_external_id):
                return
            if row[0] != PO_DRAFT:
                raise SubledgerInvariantError("PO_NOT_DRAFT", f"PO {po_number} is {row[0]}, cannot be opened.")
            self._conn.execute(
                "UPDATE purchase_order_headers SET status = ?, erp_external_id = ? WHERE po_number = ?",
                (PO_OPEN, erp_external_id, po_number),
            )

    def _require_cancellable(self, po_number: str) -> None:
        """A PO with goods received or bills committed against it cannot be cancelled."""
        if self.get_po_status(po_number) is None:
            raise SubledgerInvariantError("UNKNOWN_PO", f"PO {po_number} is not registered.")
        received = self._conn.execute(
            "SELECT 1 FROM physical_movements WHERE po_number = ? LIMIT 1", (po_number,)
        ).fetchone()
        if received is not None:
            raise SubledgerInvariantError("PO_HAS_RECEIPTS", f"PO {po_number} has physical movements.")
        billed = self._conn.execute("SELECT 1 FROM vendor_bills WHERE po_number = ? LIMIT 1", (po_number,)).fetchone()
        if billed is not None:
            raise SubledgerInvariantError("PO_HAS_BILLS", f"PO {po_number} has vendor bills.")

    def begin_cancel_po(self, po_number: str) -> None:
        """-> CANCELLING, under the write lock: from here on nothing can be received or billed against it.

        Taken before the ledger is asked to cancel the draft, so no receipt can land in between.
        Repeating it is harmless.
        """
        with sqlite_tx(self._conn):
            if self.get_po_status(po_number) in (PO_CANCELLING, PO_CANCELLED):
                return
            self._require_cancellable(po_number)
            self._set_po_status(po_number, PO_CANCELLING)

    def abort_cancel_po(self, po_number: str) -> None:
        """CANCELLING -> OPEN, when the ledger refused to cancel the draft: the PO is live again."""
        with sqlite_tx(self._conn):
            if self.get_po_status(po_number) == PO_CANCELLING:
                self._set_po_status(po_number, PO_OPEN)

    def cancel_po(self, po_number: str) -> None:
        """CANCELLING -> CANCELLED, once the ledger has cancelled the draft. Repeating it is harmless."""
        with sqlite_tx(self._conn):
            status = self.get_po_status(po_number)
            if status == PO_CANCELLED:
                return
            if status != PO_CANCELLING:
                raise SubledgerInvariantError(
                    "PO_NOT_CANCELLING", f"PO {po_number} is {status}; begin its cancellation first."
                )
            self._set_po_status(po_number, PO_CANCELLED)

    def _set_po_status(self, po_number: str, status: str) -> None:
        self._conn.execute("UPDATE purchase_order_headers SET status = ? WHERE po_number = ?", (status, po_number))

    def _close_if_fully_billed(self, po_number: str) -> None:
        lines = self._conn.execute(
            "SELECT sku, ordered_qty FROM purchase_orders WHERE po_number = ?", (po_number,)
        ).fetchall()
        if lines and all(self.billed_quantity(po_number, sku) >= Decimal(ordered) for sku, ordered in lines):
            self._conn.execute(
                "UPDATE purchase_order_headers SET status = ? WHERE po_number = ? AND status = ?",
                (PO_CLOSED, po_number, PO_OPEN),
            )

    # -- reconciliation locks (see po_locks) ---------------------------------------------------

    def lock_po(self, po_number: str, reason: str, drift_minor: int, now_utc: datetime) -> None:
        self._locks.lock(po_number, reason, drift_minor, now_utc)

    def is_po_locked(self, po_number: str) -> bool:
        return self._locks.is_locked(po_number)

    def lock_history(self, po_number: str) -> list[dict]:
        return self._locks.history(po_number)

    def unlock_po(
        self,
        po_number: str,
        *,
        auth_proof: UnlockProof,
        verifier_keys: PublicKeyRegistry,
        charter: SignedCharter,
        erp: "LedgerReader",
        now_utc: datetime,
    ) -> None:
        """Signed release of a reconciliation lock, accepted only while the PO shows zero live drift."""

        def open_findings() -> list[str]:
            return [
                finding.kind
                for finding in ledger_findings(self, erp)
                if finding.po_number == po_number and finding.blocking
            ]

        self._locks.unlock(
            po_number,
            auth_proof=auth_proof,
            verifier_keys=verifier_keys,
            charter=charter,
            open_findings=open_findings,
            now_utc=now_utc,
        )

    # -- physical movements ------------------------------------------------------------

    def line_balances(self, po_number: str, sku: str, *, delivery_id: str | None = None) -> dict[str, Decimal]:
        """Net quantity per movement family for a PO line; with `delivery_id`, for that delivery alone."""
        balances = {name: Decimal("0") for name, _ in MOVEMENTS.values()}
        rows = self._conn.execute(
            "SELECT movement_code, qty_decimal FROM physical_movements "
            "WHERE po_number = ? AND sku = ? AND (? IS NULL OR delivery_id = ?)",
            (po_number, sku, delivery_id, delivery_id),
        ).fetchall()
        for code, qty in rows:
            name, sign = MOVEMENTS[code]
            balances[name] += sign * Decimal(qty)
        return balances

    def billed_quantity(
        self, po_number: str, sku: str, *, include_reserved: bool = False, exclude_key: str | None = None
    ) -> Decimal:
        """Quantity POSTED; with `include_reserved`, also what is reserved (PENDING_POST) by other bills."""
        statuses = (BILL_POSTED, BILL_PENDING_POST) if include_reserved else (BILL_POSTED,)
        marks = ", ".join("?" for _ in statuses)
        rows = self._conn.execute(
            f"SELECT qty_decimal FROM vendor_bills WHERE po_number = ? AND sku = ? AND status IN ({marks}) "  # noqa: S608
            "AND idempotency_key != ?",
            (po_number, sku, *statuses, exclude_key or ""),
        ).fetchall()
        return sum((Decimal(r[0]) for r in rows), Decimal("0"))

    def _receipt_cap(self, po: PoLineRecord) -> Decimal:
        return po.ordered_qty * (Decimal("1") + self.over_delivery_tolerance_pct)

    def _receiving_line(self, po_number: str, sku: str, uom_code: str) -> PoLineRecord:
        """The line of an OPEN PO that a movement in `uom_code` may be posted against."""
        po = self._po_line(po_number, sku)
        self._require_open(po_number)
        if po.uom_code != uom_code.upper():
            raise SubledgerInvariantError("UOM_MISMATCH", f"Expected {po.uom_code}, got {uom_code}.")
        return po

    def receivable_quantity(self, po_number: str, sku: str, uom_code: str) -> Decimal:
        """How much of an OPEN PO line can still enter blocked receipt (103, net) under the ordered cap."""
        po = self._receiving_line(po_number, sku, uom_code)
        return self._receipt_cap(po) - self.line_balances(po_number, sku)["103_net"]

    def _check_mass_invariants(self, po: PoLineRecord, balances: dict[str, Decimal], movement_code: str) -> None:
        n103, n105, n124, n122, n555 = (balances[k] for k in ("103_net", "105_net", "124_net", "122_net", "555_net"))
        if min(balances.values()) < 0:
            raise SubledgerInvariantError("NEGATIVE_BALANCE", f"Movement {movement_code} drives a balance negative.")
        cap = self._receipt_cap(po)
        if n103 > cap or n105 > cap:
            raise SubledgerInvariantError(
                "OVER_RECEIPT_EXCEEDS_PO", f"Net receipt 103={n103} / 105={n105} exceeds the ordered {cap}."
            )
        if (n105 + n124 + n555) > n103:
            raise SubledgerInvariantError(
                "MASS_CONSERVATION_BREACH",
                f"Released 105 ({n105}) + returned 124 ({n124}) + scrapped 555 ({n555}) exceeds blocked receipt "
                f"103 ({n103}).",
            )
        if n122 > n105:
            raise SubledgerInvariantError(
                "MOVEMENT_TYPE_ERROR",
                f"Valuated return 122 ({n122}) exceeds released 105 ({n105}); use 124 before 105.",
            )
        billed = self.billed_quantity(po.po_number, po.sku, include_reserved=True)
        if (n105 - n122) < billed:
            raise SubledgerInvariantError(
                "ALREADY_BILLED_STOCK_LOCKED",
                f"Net released stock ({n105 - n122}) would drop below billed qty ({billed}); issue a credit first.",
            )

    def record_movement(
        self,
        *,
        event_id: str,
        po_number: str,
        delivery_id: str,
        sku: str,
        uom_code: str,
        movement_code: str,
        qty_decimal: str | Decimal,
        ts_utc: datetime,
        counter_badge_id: str | None = None,
        source_envelope: tuple[str, int] | None = None,
    ) -> None:
        """Append one physical movement after checking the mass-conservation invariants inline.

        `source_envelope` is the `(site_id, seq_no)` of the gateway envelope the movement comes from;
        a movement posted without one has no site proof behind it and the SQL audit reports it.
        """
        if movement_code not in MOVEMENTS:
            raise SubledgerInvariantError("INVALID_MOVEMENT_CODE", f"Unsupported movement {movement_code!r}.")
        qty_str = normalize_decimal_str(qty_decimal, allow_zero=False)
        with sqlite_tx(self._conn):
            po = self._receiving_line(po_number, sku, uom_code)
            balances = self.line_balances(po_number, sku)
            name, sign = MOVEMENTS[movement_code]
            balances[name] += sign * Decimal(qty_str)
            self._check_mass_invariants(po, balances, movement_code)
            what = (event_id, po_number, delivery_id, sku, po.uom_code, movement_code, qty_str, po.unit_price_minor)
            proof = (counter_badge_id, *(source_envelope or (None, None)), ensure_utc(ts_utc).isoformat())
            try:
                self._conn.execute(
                    "INSERT INTO physical_movements (event_id, po_number, delivery_id, sku, uom_code, movement_code, "
                    " qty_decimal, unit_cost_minor, counter_badge_id, source_site_id, source_seq_no, ts_utc) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    what + proof,
                )
            except sqlite3.IntegrityError as error:
                raise SubledgerInvariantError(
                    "DUPLICATE_MOVEMENT_EVENT", f"Movement event {event_id!r} is already recorded."
                ) from error

    # -- staging: 3-way match and draft POs -------------------------------------------------

    def expected_exposure_minor(self, operation: LedgerOperation, lines: tuple[CommandLine, ...]) -> int:
        """The core's own valuation of a command; the writeback engine recomputes it before writing.

        A vendor bill is exposed for what it charges. A draft PO is exposed for the larger of the
        quoted price and the catalog's standard cost, so an under-quoted order cannot hide its size.
        """
        total = 0
        for line in lines:
            unit_value = line.unit_price_minor
            if operation == LedgerOperation.CREATE_DRAFT_PO:
                unit_value = max(unit_value, self._master(line.sku).standard_cost_minor)
            total += line_amount_minor(parse_decimal(line.qty_decimal), unit_value)
        return total

    def _check_price(self, po: PoLineRecord, invoiced_price_minor: int) -> None:
        """Unit price against the PO. A PO priced at zero accepts only a zero-priced line."""
        if po.unit_price_minor == 0:
            if invoiced_price_minor > 0:
                raise SubledgerInvariantError(
                    "PRICE_VARIANCE_EXCEEDED", f"PO price for {po.sku} is 0; invoiced {invoiced_price_minor}."
                )
            return
        variance = abs(Decimal(invoiced_price_minor - po.unit_price_minor)) / Decimal(po.unit_price_minor)
        if variance > self.price_tolerance_pct:
            raise SubledgerInvariantError(
                "PRICE_VARIANCE_EXCEEDED",
                f"Unit price {invoiced_price_minor} diverges {variance:.2%} from PO {po.unit_price_minor}.",
            )

    def _check_billable(
        self, po_number: str, sku: str, claim_qty: Decimal, *, overbilling_code: str, exclude_key: str | None = None
    ) -> Decimal:
        """Whole-invoice quantity for one SKU, plus everything already billed or reserved, against
        verified receipts and the ordered quantity."""
        po = self.get_po_line(po_number, sku)
        if po is None:
            raise SubledgerInvariantError("CRACK1_PO_SKU_MISMATCH", f"SKU {sku!r} is not on PO {po_number!r}.")
        balances = self.line_balances(po_number, sku)
        net_received = balances["105_net"] - balances["122_net"]
        if net_received <= 0:
            raise SubledgerInvariantError(
                "CRACK1_NO_PHYSICAL_RECEIPT", f"No verified 105 physical receipt exists for {po_number}/{sku}."
            )
        committed = self.billed_quantity(po_number, sku, include_reserved=True, exclude_key=exclude_key) + claim_qty
        if committed > net_received:
            raise SubledgerInvariantError(
                overbilling_code, f"Cumulative billed ({committed}) exceeds net received 105 ({net_received})."
            )
        if committed > self._receipt_cap(po):
            raise SubledgerInvariantError(
                "OVER_BILLING_EXCEEDS_PO", f"Cumulative billed ({committed}) exceeds ordered {self._receipt_cap(po)}."
            )
        return net_received

    def _matched_line(self, proposal: InboundDocumentProposal, line: ProposalLine) -> CommandLine:
        """One invoice line anchored to its PO line: same SKU, supplier, currency, unit and price."""
        po = self.get_po_line(proposal.claimed_po_number, line.claimed_sku)
        if po is None:
            raise SubledgerInvariantError(
                "CRACK1_PO_SKU_MISMATCH",
                f"Invoice SKU {line.claimed_sku!r} is not on PO {proposal.claimed_po_number!r}.",
            )
        if po.supplier_tax_id != proposal.claimed_supplier_tax_id:
            raise SubledgerInvariantError(
                "CRACK1_SUPPLIER_MISMATCH",
                f"Invoice supplier {proposal.claimed_supplier_tax_id!r} != PO supplier {po.supplier_tax_id!r}.",
            )
        if po.currency != proposal.currency:
            raise SubledgerInvariantError("CURRENCY_MISMATCH", f"Invoice {proposal.currency} != PO {po.currency}.")
        if po.uom_code != line.uom_code:
            raise SubledgerInvariantError("UOM_MISMATCH", f"Invoice UoM {line.uom_code} != PO UoM {po.uom_code}.")
        self._check_price(po, line.unit_price_minor)
        return CommandLine(
            sku=po.sku, uom_code=po.uom_code, qty_decimal=line.qty_decimal, unit_price_minor=line.unit_price_minor
        )

    def stage_three_way_match(
        self, proposal: InboundDocumentProposal, *, revision_no: int = 0, initiator_id: str | None = None
    ) -> StagedOperationProposal:
        """Deterministic 3-way match (PO, verified 105 receipt, vendor invoice).

        `revision_no` gives a vetoed or expired document a new idempotency key so it can be
        submitted again as an explicit revision.
        """
        po_number = proposal.claimed_po_number
        if self.is_po_locked(po_number):
            raise SubledgerInvariantError(
                "PO_RECONCILIATION_LOCKED", f"PO {po_number} is locked by unresolved GL reconciliation drift."
            )
        lines = tuple(self._matched_line(proposal, line) for line in proposal.lines)
        self._require_open(po_number)
        notes = []
        for sku, quantity in qty_by_sku(lines).items():
            net_received = self._check_billable(po_number, sku, quantity, overbilling_code="MASS_OVERBILLING_REJECTED")
            notes.append(f"3WAY_OK:{sku} qty={quantity} net_105={net_received}")
        effective_initiator = (
            initiator_id
            if initiator_id is not None
            else (f"edge:{proposal.proposal_id}" if proposal.taint == Taint.UNTRUSTED_AI else None)
        )
        identity = {
            "op": LedgerOperation.POST_VENDOR_BILL.value,
            "po": po_number,
            "supplier": proposal.claimed_supplier_tax_id,
            "doc": proposal.claimed_doc_number,
            "rev": revision_no,
            "lines": [ln.model_dump(mode="json") for ln in lines],
        }
        staged = build_staged(
            key_prefix="bill-",
            identity=identity,
            operation=LedgerOperation.POST_VENDOR_BILL,
            po_number=po_number,
            supplier_tax_id=proposal.claimed_supplier_tax_id,
            doc_number=proposal.claimed_doc_number,
            currency=proposal.currency,
            lines=lines,
            source_taint=proposal.taint,
            computed_exposure_minor=self.expected_exposure_minor(LedgerOperation.POST_VENDOR_BILL, lines),
            source_document_sha256=proposal.source_sha256,
            match_notes=tuple(notes),
            initiator_id=effective_initiator,
        )
        self._require_unique_invoice(staged.supplier_tax_id, staged.doc_number, staged.idempotency_key)
        return staged

    def _draft_line(self, sku: str, uom_code: str, qty_raw: str | Decimal, price_minor: int) -> CommandLine:
        if not uom_code or not uom_code.strip():
            raise SubledgerInvariantError("MISSING_UOM_FAIL_CLOSED", f"SKU {sku} missing uom_code.")
        master = self._master(sku)
        if master.uom_code != uom_code.upper():
            raise SubledgerInvariantError("UOM_MISMATCH", f"Expected {master.uom_code}, got {uom_code}.")
        return CommandLine(
            sku=sku,
            uom_code=master.uom_code,
            qty_decimal=normalize_decimal_str(qty_raw, allow_zero=False),
            unit_price_minor=price_minor,
        )

    def _register_draft(
        self, po_number: str, supplier_tax_id: str, currency: str, lines: tuple[CommandLine, ...]
    ) -> None:
        """Register the PO this draft describes, or check that what is registered is exactly this."""
        self._ensure_draft_header(po_number, supplier_tax_id, currency)
        staged = {ln.sku: (ln.uom_code, ln.qty_decimal, ln.unit_price_minor) for ln in lines}
        rows = self._conn.execute(
            "SELECT sku, uom_code, ordered_qty, unit_price_minor FROM purchase_orders WHERE po_number = ?", (po_number,)
        ).fetchall()
        registered = {row[0]: (row[1], row[2], int(row[3])) for row in rows}
        if not registered:
            self._conn.executemany(
                "INSERT INTO purchase_orders (po_number, sku, uom_code, ordered_qty, unit_price_minor) "
                "VALUES (?, ?, ?, ?, ?)",
                [(po_number, sku, uom, qty, price) for sku, (uom, qty, price) in staged.items()],
            )
        elif registered != staged:
            raise SubledgerInvariantError(
                "PO_LINE_ALREADY_EXISTS", f"PO {po_number} is registered with different lines; lines are immutable."
            )

    def stage_draft_po_command(
        self,
        *,
        po_number: str,
        supplier_tax_id: str,
        lines: list[tuple[str, str, str | Decimal, int]],
        currency: str = "USD",
        source_taint: Taint = Taint.TRUSTED_CORE,
        initiator_id: str | None = None,
    ) -> StagedOperationProposal:
        """Stage the creation of a draft PO; the PO is registered here as DRAFT with these exact lines."""
        if not self.catalog.has_supplier(supplier_tax_id):
            raise SubledgerInvariantError("UNKNOWN_SUPPLIER", f"Supplier {supplier_tax_id!r} unknown.")
        if self.is_po_locked(po_number):
            raise SubledgerInvariantError("PO_RECONCILIATION_LOCKED", f"PO {po_number} is locked.")
        command_lines = tuple(self._draft_line(*line) for line in lines)
        if len({ln.sku for ln in command_lines}) != len(command_lines):
            raise SubledgerInvariantError("DUPLICATE_PO_LINE", f"PO {po_number} repeats a SKU.")
        with sqlite_tx(self._conn):
            self._register_draft(po_number, supplier_tax_id, currency.upper(), command_lines)
        identity = {
            "po": po_number,
            "supplier": supplier_tax_id,
            "lines": [ln.model_dump(mode="json") for ln in command_lines],
        }
        return build_staged(
            key_prefix="dpo-",
            identity=identity,
            operation=LedgerOperation.CREATE_DRAFT_PO,
            po_number=po_number,
            supplier_tax_id=supplier_tax_id,
            doc_number=po_number,
            currency=currency.upper(),
            lines=command_lines,
            source_taint=source_taint,
            computed_exposure_minor=self.expected_exposure_minor(LedgerOperation.CREATE_DRAFT_PO, command_lines),
            initiator_id=initiator_id,
        )

    # -- vendor bills ----------------------------------------------------------------------

    def assert_can_post_bill(self, bill: BillDocument) -> None:
        """Lock, PO state and whole-invoice quantities, re-verified right before the ERP write."""
        if self.is_po_locked(bill.po_number):
            raise SubledgerInvariantError(
                "PO_RECONCILIATION_LOCKED", f"PO {bill.po_number} became locked before bill posting."
            )
        self._require_open(bill.po_number)
        self._require_unique_invoice(bill.supplier_tax_id, bill.doc_number, bill.idempotency_key)
        for sku, quantity in qty_by_sku(bill.lines).items():
            self._check_billable(
                bill.po_number,
                sku,
                quantity,
                overbilling_code="TOCTOU_OVERBILLING_REJECTED",
                exclude_key=bill.idempotency_key,
            )

    def limit_breaches(self, bill: BillDocument) -> tuple[str, ...]:
        """The limits recording `bill` now would break, without recording it.

        Limits are the received and ordered quantities, one live bill per supplier invoice, and a PO
        that can carry a bill at all (OPEN or CLOSED: not a draft, not cancelled). A lock is not a
        limit: it decides when to write, not how much.
        """
        breaches: list[str] = []
        if self.get_po_status(bill.po_number) not in (PO_OPEN, PO_CLOSED):
            breaches.append("PO_NOT_BILLABLE")
        try:
            self._require_unique_invoice(bill.supplier_tax_id, bill.doc_number, bill.idempotency_key)
        except SubledgerInvariantError as breach:
            breaches.append(breach.code)
        for sku, quantity in qty_by_sku(bill.lines).items():
            try:
                self._check_billable(
                    bill.po_number,
                    sku,
                    quantity,
                    overbilling_code="TOCTOU_OVERBILLING_REJECTED",
                    exclude_key=bill.idempotency_key,
                )
            except SubledgerInvariantError as breach:
                breaches.append(breach.code)
        return tuple(dict.fromkeys(breaches))

    def _require_unique_invoice(self, supplier_tax_id: str, doc_number: str, idempotency_key: str) -> None:
        """One live bill per supplier and invoice number: the same invoice read twice is not paid twice."""
        twin = self._conn.execute(
            "SELECT idempotency_key FROM vendor_bills WHERE supplier_tax_id = ? AND doc_number = ? "
            "AND status IN (?, ?) AND idempotency_key != ? LIMIT 1",
            (supplier_tax_id, doc_number, BILL_PENDING_POST, BILL_POSTED, idempotency_key),
        ).fetchone()
        if twin is not None:
            raise SubledgerInvariantError(
                "DUPLICATE_INVOICE_NUMBER",
                f"Invoice {doc_number!r} of supplier {supplier_tax_id} is already reserved or posted as {twin[0]}.",
            )

    def bill_status(self, idempotency_key: str) -> str | None:
        row = self._conn.execute(
            "SELECT status FROM vendor_bills WHERE idempotency_key = ? LIMIT 1", (idempotency_key,)
        ).fetchone()
        return None if row is None else str(row[0])

    def reserve_bill(self, bill: BillDocument, now_utc: datetime, *, validate: bool = True) -> None:
        """Reserve a bill's quantities (`PENDING_POST`) before the ERP is called; safe to repeat.

        `validate=False` is only for recording a bill the ERP already holds: reality is written
        down even when today's checks would no longer accept it.
        """
        with sqlite_tx(self._conn):
            status = self.bill_status(bill.idempotency_key)
            if status in (BILL_PENDING_POST, BILL_POSTED):
                return
            if validate:
                self.assert_can_post_bill(bill)
            if status == BILL_ABORTED:
                self._conn.execute(
                    "UPDATE vendor_bills SET status = ? WHERE idempotency_key = ?",
                    (BILL_PENDING_POST, bill.idempotency_key),
                )
                return
            self._conn.executemany(
                "INSERT INTO vendor_bills (bill_key, idempotency_key, erp_external_ref, po_number, supplier_tax_id, "
                " doc_number, sku, uom_code, qty_decimal, unit_price_minor, amount_minor, currency, status, "
                " source_document_sha256, ts_utc) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        f"{bill.idempotency_key}:{index}",
                        bill.idempotency_key,
                        bill.erp_external_ref,
                        bill.po_number,
                        bill.supplier_tax_id,
                        bill.doc_number,
                        line.sku,
                        line.uom_code,
                        line.qty_decimal,
                        line.unit_price_minor,
                        line_amount_minor(parse_decimal(line.qty_decimal), line.unit_price_minor),
                        bill.currency,
                        BILL_PENDING_POST,
                        bill.source_document_sha256,
                        ensure_utc(now_utc).isoformat(),
                    )
                    for index, line in enumerate(bill.lines, start=1)
                ],
            )

    def settle_bill(self, idempotency_key: str) -> None:
        """PENDING_POST -> POSTED once the ERP holds the bill; closes the PO if it is now fully billed."""
        with sqlite_tx(self._conn):
            row = self._conn.execute(
                "SELECT po_number, status FROM vendor_bills WHERE idempotency_key = ? LIMIT 1", (idempotency_key,)
            ).fetchone()
            if row is None or row[1] == BILL_ABORTED:
                raise SubledgerInvariantError("BILL_RESERVATION_LOST", f"No live reservation for {idempotency_key!r}.")
            self._conn.execute(
                "UPDATE vendor_bills SET status = ? WHERE idempotency_key = ? AND status = ?",
                (BILL_POSTED, idempotency_key, BILL_PENDING_POST),
            )
            self._close_if_fully_billed(row[0])

    def abort_bill_reservation(self, idempotency_key: str) -> None:
        """PENDING_POST -> ABORTED when the ERP confirms the bill never landed."""
        with sqlite_tx(self._conn):
            self._conn.execute(
                "UPDATE vendor_bills SET status = ? WHERE idempotency_key = ? AND status = ?",
                (BILL_ABORTED, idempotency_key, BILL_PENDING_POST),
            )

    def bill_documents(self, status: str) -> list[dict]:
        """One row per bill (its lines summed) in the given status, for document-level reconciliation."""
        rows = self._conn.execute(
            "SELECT idempotency_key, erp_external_ref, po_number, supplier_tax_id, currency, SUM(amount_minor) "
            "FROM vendor_bills WHERE status = ? GROUP BY idempotency_key ORDER BY idempotency_key",
            (status,),
        ).fetchall()
        keys = ("idempotency_key", "erp_external_ref", "po_number", "supplier_tax_id", "currency", "amount_minor")
        return [dict(zip(keys, row, strict=True)) for row in rows]

    # -- site seam: blind count, returns and scrap (see site_ingest) -------------------------------

    def issue_blind_challenge(
        self,
        *,
        challenge_id: str,
        delivery_id: str,
        po_number: str,
        bin_location: str,
        sku: str,
        uom_code: str,
        expected_qty_decimal: str | Decimal,
        issued_at_utc: datetime,
        expires_at_utc: datetime,
        nonce: str | None = None,
    ) -> BlindCountChallenge:
        """Issue a blind-count challenge for one delivery and SKU; the expected quantity never leaves the server."""
        return self._site_desk.issue_blind_challenge(
            challenge_id=challenge_id,
            delivery_id=delivery_id,
            po_number=po_number,
            bin_location=bin_location,
            sku=sku,
            uom_code=uom_code,
            expected_qty_decimal=expected_qty_decimal,
            issued_at_utc=issued_at_utc,
            expires_at_utc=expires_at_utc,
            nonce=nonce,
        )

    def ingest_site_envelope(self, env: SiteToServerEnvelope, *, now_utc: datetime) -> list[str]:
        """Apply one gateway envelope atomically; sending it again is acknowledged without repeating it."""
        return self._site_desk.ingest(env, now_utc=now_utc)

    def site_disposition(self, site_id: str, seq_no: int) -> ServerDisposition:
        """The server's signed verdict on an ingested envelope, for the site node to apply."""
        return self._site_desk.disposition(site_id, seq_no)

    def site_dead_letters(self) -> list[dict]:
        """Envelopes that were recorded and rejected: undone completely, kept for an operator."""
        return self._site_desk.dead_letters()
