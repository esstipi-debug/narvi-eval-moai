"""Level-0 offline forensic assertions for Procurement Negotiation (0 LLM).

Follows the exact contract and conventions of
``erp-control-seam/src/erp_control_seam/adapters/level0/p2p_assertions.py``:
  - Closed three-value statuses: ``"VIOLATIONS" | "CLEAN" | "NOT_EVALUABLE"``
  - Exact ``Decimal(prec=100)`` and integer micro-unit (``*_e6``) arithmetic
  - Missing data or missing caller thresholds NEVER default silently to ``CLEAN``
    or ``0.0``; they emit ``NOT_EVALUABLE`` with an explicit ``reason``.

Implemented assertions:
  - ``NEG_L0_1_PRICE_DISPERSION``: cross-supplier / cross-site unit price
    dispersion on identical SKUs in the same currency.
  - ``NEG_L0_2_LEAD_TIME_PADDING_AND_UNDERSTATEMENT``: measured vs. declared
    ``lead_time_gap`` using ``src.supplier_scorecard.score_supplier`` and exact
    Decimal math, catching both padding (e.g. Hidraulica Austral 75d vs ~30d)
    and understatement (e.g. Rodamientos Andes 21d vs up to 43d).
  - ``NEG_L0_3_SUPPLIER_CONCENTRATION_HOLDUP``: spend share concentration and
    single-source hold-up exposure on Kraljic ``bottleneck`` / ``strategic`` SKUs.
  - ``NEG_L0_4_ITERATIVE_SPLIT_AND_PHANTOM_ANCHOR``: cumulative iterative
    split-PO detection (anti-Kurakin) + phantom-anchor check against historical
    ``agreed_prices`` (returns ``NOT_EVALUABLE`` whenever ``agreed_prices`` is
    absent).
"""

from __future__ import annotations

import csv
import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

from src.supplier_scorecard import LEAD_TIME_MEASURED, score_supplier

from .contracts import EXACT_CTX, VerdictStatus, decimal_to_e6

VIOLATIONS: VerdictStatus = "VIOLATIONS"
CLEAN: VerdictStatus = "CLEAN"
NOT_EVALUABLE: VerdictStatus = "NOT_EVALUABLE"

_VALID_STATUSES = frozenset({VIOLATIONS, CLEAN, NOT_EVALUABLE})
_CRITICAL_QUADRANTS = frozenset({"bottleneck", "strategic"})
_ZERO = Decimal("0")
_ONE = Decimal("1")


@dataclass(frozen=True)
class NegotiationAssertionResult:
    """Closed-status forensic verdict matching ``p2p_assertions.AssertionResult``."""

    name: str
    status: VerdictStatus
    rows: tuple[tuple[str, str, str], ...] = ()
    reason: str | None = None
    evaluated: int | None = None
    summary_metrics: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.status not in _VALID_STATUSES:
            raise ValueError(f"invalid status {self.status!r}; expected one of {_VALID_STATUSES}")
        if self.status == NOT_EVALUABLE:
            if self.evaluated is not None:
                raise ValueError("NOT_EVALUABLE must have evaluated=None")
            if not (self.reason or "").strip():
                raise ValueError("NOT_EVALUABLE requires a non-empty reason")
            if self.rows:
                raise ValueError("NOT_EVALUABLE must not carry violation rows")
        elif self.status == VIOLATIONS:
            if not self.rows:
                raise ValueError("VIOLATIONS requires at least one finding row")
            if self.evaluated is None:
                raise ValueError("VIOLATIONS requires a non-None evaluated count")
        elif self.status == CLEAN:
            if self.rows:
                raise ValueError("CLEAN must have empty rows")
            if self.evaluated is None:
                raise ValueError("CLEAN requires a non-None evaluated count")

    def metrics_dict(self) -> dict[str, str]:
        return dict(self.summary_metrics)


def _fmt_e6(value_e6: int) -> str:
    return format(Decimal(value_e6).scaleb(-6), "f")


def _parse_price_e6(row: Mapping[str, object], key_e6: str = "unit_price_e6", key_dec: str = "unit_price") -> int | None:
    raw_e6 = row.get(key_e6)
    if raw_e6 is not None and raw_e6 != "":
        if isinstance(raw_e6, bool):
            return None
        if isinstance(raw_e6, int):
            return raw_e6
        try:
            return int(str(raw_e6).strip())
        except ValueError:
            return None
    raw_dec = row.get(key_dec)
    if raw_dec is not None and raw_dec != "":
        if isinstance(raw_dec, bool):
            return None
        if isinstance(raw_dec, float):
            return decimal_to_e6(Decimal(str(raw_dec)))
        try:
            return decimal_to_e6(raw_dec if isinstance(raw_dec, (Decimal, int, str)) else str(raw_dec))
        except (ValueError, TypeError, InvalidOperation):
            return None
    return None


def _parse_decimal(value: object) -> Decimal | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        dec = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return dec if dec.is_finite() else None


def _parse_iso_day(value: object) -> date | None:
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None


def _exact_sample_std(values: Sequence[Decimal]) -> Decimal | None:
    """Sample standard deviation in Decimal(prec=100); None when < 2 observations."""
    n = len(values)
    if n < 2:
        return None
    mean = EXACT_CTX.divide(sum(values, _ZERO), Decimal(n))
    ss = sum((EXACT_CTX.multiply(EXACT_CTX.subtract(v, mean), EXACT_CTX.subtract(v, mean)) for v in values), _ZERO)
    var = EXACT_CTX.divide(ss, Decimal(n - 1))
    return EXACT_CTX.sqrt(var)


def _exact_p90(values: Sequence[Decimal]) -> Decimal | None:
    """Linear-interpolated 90th percentile in Decimal(prec=100)."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = EXACT_CTX.multiply(Decimal("0.9"), Decimal(len(ordered) - 1))
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = EXACT_CTX.subtract(pos, Decimal(lo))
    return EXACT_CTX.add(ordered[lo], EXACT_CTX.multiply(EXACT_CTX.subtract(ordered[hi], ordered[lo]), frac))


# ── NEG_L0_1: Cross-Supplier / Cross-Site Price Dispersion ────────────────────


def _group_po_lines_for_dispersion(
    po_lines: Sequence[Mapping[str, object]],
) -> tuple[dict[tuple[str, str], list[tuple[str, str, int, str]]], str | None]:
    groups: dict[tuple[str, str], list[tuple[str, str, int, str]]] = defaultdict(list)
    missing_sku = 0
    missing_price = 0
    missing_supplier = 0

    for idx, row in enumerate(po_lines):
        sku = str(row.get("sku") or row.get("product_id") or "").strip()
        supplier = str(row.get("supplier_key") or row.get("vendor_key") or row.get("supplier") or "").strip()
        site = str(row.get("site_id") or row.get("plant") or "DEFAULT").strip()
        currency = str(row.get("currency") or "USD").strip().upper()
        po_ref = str(row.get("po_key") or row.get("po_id") or f"row:{idx + 1}").strip()
        price_e6 = _parse_price_e6(row)

        if not sku:
            missing_sku += 1
        elif not supplier:
            missing_supplier += 1
        elif price_e6 is None:
            missing_price += 1
        else:
            groups[(sku, currency)].append((supplier, site, price_e6, po_ref))

    if groups:
        return groups, None
    missing_cols: list[str] = []
    if missing_sku:
        missing_cols.append("po_lines.sku")
    if missing_supplier:
        missing_cols.append("po_lines.supplier_key")
    if missing_price:
        missing_cols.append("po_lines.unit_price_e6")
    return groups, (",".join(missing_cols) if missing_cols else "po_lines.sku,po_lines.unit_price_e6")


def _evaluate_dispersion_group(
    sku: str,
    currency: str,
    entries: list[tuple[str, str, int, str]],
    threshold_pct: Decimal,
) -> tuple[tuple[str, str, str] | None, Decimal]:
    distinct_suppliers = {s for s, _, _, _ in entries}
    distinct_sites = {site for _, site, _, _ in entries}
    min_entry = min(entries, key=lambda e: (e[2], e[0], e[1], e[3]))
    max_entry = max(entries, key=lambda e: (e[2], e[0], e[1], e[3]))
    min_p, max_p = min_entry[2], max_entry[2]

    if min_p <= 0:
        row = (
            f"sku:{sku} currency:{currency}",
            "NON_POSITIVE_UNIT_PRICE",
            f"non-positive unit price {_fmt_e6(min_p)} on {min_entry[3]} ({min_entry[0]})",
        )
        return row, _ZERO

    disp = EXACT_CTX.divide(Decimal(max_p - min_p), Decimal(min_p))
    if disp <= threshold_pct:
        return None, disp

    if len(distinct_suppliers) >= 2 and len(distinct_sites) >= 2:
        code = "CROSS_SUPPLIER_AND_SITE_PRICE_DISPERSION"
    elif len(distinct_suppliers) >= 2:
        code = "CROSS_SUPPLIER_PRICE_DISPERSION"
    else:
        code = "CROSS_SITE_PRICE_DISPERSION"
    pct_str = format(EXACT_CTX.multiply(disp, Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
    thr_str = format(EXACT_CTX.multiply(threshold_pct, Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
    detail = (
        f"sku {sku} ({currency}): min {_fmt_e6(min_p)} ({min_entry[0]}@{min_entry[1]}, {min_entry[3]}) "
        f"vs max {_fmt_e6(max_p)} ({max_entry[0]}@{max_entry[1]}, {max_entry[3]}); "
        f"dispersion {pct_str}% > threshold {thr_str}%"
    )
    return (f"sku:{sku} currency:{currency}", code, detail), disp


def check_price_dispersion(
    po_lines: Sequence[Mapping[str, object]] | None,
    *,
    dispersion_threshold_pct: Decimal | None,
) -> NegotiationAssertionResult:
    """NEG_L0_1_PRICE_DISPERSION: unit price dispersion across suppliers/sites on identical SKU."""
    name = "NEG_L0_1_PRICE_DISPERSION"
    if not po_lines:
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason="NO_SOURCE:po_lines")
    if dispersion_threshold_pct is None:
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason="NO_DISPERSION_THRESHOLD")
    if (
        not isinstance(dispersion_threshold_pct, Decimal)
        or not dispersion_threshold_pct.is_finite()
        or dispersion_threshold_pct < _ZERO
    ):
        raise ValueError(f"dispersion_threshold_pct must be finite Decimal >= 0, got {dispersion_threshold_pct!r}")

    groups, missing_reason = _group_po_lines_for_dispersion(po_lines)
    if missing_reason is not None:
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason=f"NO_COLUMN:{missing_reason}")

    rows: list[tuple[str, str, str]] = []
    comparable_lines = 0
    comparable_groups = 0
    max_observed_disp = _ZERO

    for (sku, currency), entries in sorted(groups.items()):
        if len({(s, site) for s, site, _, _ in entries}) < 2:
            continue
        comparable_groups += 1
        comparable_lines += len(entries)
        finding, disp = _evaluate_dispersion_group(sku, currency, entries, dispersion_threshold_pct)
        max_observed_disp = max(max_observed_disp, disp)
        if finding is not None:
            rows.append(finding)

    if comparable_groups == 0:
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason="NO_COMPARABLE_SKU_GROUPS")

    metrics = (
        ("comparable_groups", str(comparable_groups)),
        ("max_dispersion_pct", format(EXACT_CTX.multiply(max_observed_disp, Decimal(100)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), "f")),
    )
    return NegotiationAssertionResult(
        name=name,
        status=VIOLATIONS if rows else CLEAN,
        rows=tuple(rows),
        evaluated=comparable_lines,
        summary_metrics=metrics,
    )


# ── NEG_L0_2: Lead-Time Padding & Understatement ──────────────────────────────


@dataclass(frozen=True)
class SupplierLeadTimeAudit:
    """Per-supplier measured vs. declared lead-time evidence."""

    supplier: str
    deliveries: int
    declared_mean_days: Decimal
    measured_mean_days: Decimal
    measured_std_days: Decimal | None  # None if < 2 deliveries
    measured_p90_days: Decimal
    lead_time_gap_days: Decimal  # measured_mean - declared_mean (signed)
    relative_gap_pct: Decimal
    classification: str  # "LEAD_TIME_PADDING" | "LEAD_TIME_UNDERSTATEMENT" | "ALIGNED"
    scored_po_ids: tuple[str, ...]
    skus: tuple[str, ...]


def load_receipts_portfolio_csv(csv_path: str | Path) -> list[dict[str, object]]:
    """Read a receipts portfolio CSV (such as Kern's ``data/sample_receipts_portfolio.csv``)."""
    path = Path(csv_path)
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def _measured_lead_time_for_row(row: Mapping[str, object]) -> Decimal | None:
    """Return measured lead time ONLY from actual delivery dates or explicit 'measured' source.

    Rows tagged ``lead_time_source='declared'`` (or any non-measured source) are strictly
    rejected so a supplier's promise can never be scored as a measured delivery.
    """
    src_raw = str(row.get("lead_time_source") or "").strip().lower()
    if src_raw and src_raw != LEAD_TIME_MEASURED:
        return None
    d_ord = _parse_iso_day(row.get("order_date"))
    d_rec = _parse_iso_day(row.get("receipt_date"))
    if d_ord is not None and d_rec is not None:
        return Decimal((d_rec - d_ord).days)
    if src_raw == LEAD_TIME_MEASURED:
        return _parse_decimal(row.get("lead_time_days"))
    return None


def audit_supplier_lead_times(
    receipts: Sequence[Mapping[str, object]],
    *,
    materiality_pct: Decimal = Decimal("0.10"),
) -> tuple[SupplierLeadTimeAudit, ...]:
    """Compute exact measured vs. declared lead-time audits per supplier."""
    by_supplier: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in receipts:
        supplier = str(row.get("supplier") or row.get("supplier_key") or row.get("vendor_key") or "").strip()
        if not supplier:
            continue
        declared = _parse_decimal(row.get("declared_lead_time_days"))
        measured = _measured_lead_time_for_row(row)
        if measured is None or declared is None:
            continue
        by_supplier[supplier].append(
            {
                "supplier": supplier,
                "po_id": str(row.get("po_id") or row.get("po_key") or "").strip(),
                "product_id": str(row.get("product_id") or row.get("sku") or "").strip(),
                "lead_time_days": measured,
                "declared_lead_time_days": declared,
                "lead_time_source": LEAD_TIME_MEASURED,
            }
        )

    audits: list[SupplierLeadTimeAudit] = []
    for supplier, rows in sorted(by_supplier.items()):
        if len(rows) < 2:
            continue
        # Cross-check through Kern's IMPL supplier_scorecard.score_supplier
        sc_rows = [
            {
                "po_id": r["po_id"],
                "product_id": r["product_id"],
                "lead_time_days": float(r["lead_time_days"]),
                "declared_lead_time_days": float(r["declared_lead_time_days"]),
                "lead_time_source": LEAD_TIME_MEASURED,
            }
            for r in rows
        ]
        sc = score_supplier(supplier, sc_rows)

        measured_vals = [r["lead_time_days"] for r in rows]
        declared_vals = [r["declared_lead_time_days"] for r in rows]
        meas_mean = EXACT_CTX.divide(sum(measured_vals, _ZERO), Decimal(len(measured_vals)))
        decl_mean = EXACT_CTX.divide(sum(declared_vals, _ZERO), Decimal(len(declared_vals)))
        meas_std = _exact_sample_std(measured_vals)
        meas_p90 = _exact_p90(measured_vals)
        assert meas_p90 is not None
        gap = EXACT_CTX.subtract(meas_mean, decl_mean)
        rel_gap = EXACT_CTX.divide(gap, decl_mean) if decl_mean > _ZERO else _ZERO
        p90_over_rel = (
            EXACT_CTX.divide(EXACT_CTX.subtract(meas_p90, decl_mean), decl_mean)
            if decl_mean > _ZERO
            else _ZERO
        )

        if decl_mean > _ZERO and rel_gap <= -materiality_pct:
            cls_label = "LEAD_TIME_PADDING"
        elif decl_mean > _ZERO and (rel_gap >= materiality_pct or (gap > _ZERO and p90_over_rel >= materiality_pct)):
            cls_label = "LEAD_TIME_UNDERSTATEMENT"
        else:
            cls_label = "ALIGNED"

        audits.append(
            SupplierLeadTimeAudit(
                supplier=supplier,
                deliveries=len(rows),
                declared_mean_days=decl_mean,
                measured_mean_days=meas_mean,
                measured_std_days=meas_std,
                measured_p90_days=meas_p90,
                lead_time_gap_days=gap,
                relative_gap_pct=rel_gap,
                classification=cls_label,
                scored_po_ids=sc.scored_po_ids,
                skus=tuple(sorted({str(r["product_id"]) for r in rows if r["product_id"]})),
            )
        )
    return tuple(audits)


def check_lead_time_padding_and_understatement(
    receipts: Sequence[Mapping[str, object]] | None,
    *,
    materiality_pct: Decimal | None = Decimal("0.10"),
) -> NegotiationAssertionResult:
    """NEG_L0_2_LEAD_TIME_PADDING_AND_UNDERSTATEMENT over delivery receipts."""
    name = "NEG_L0_2_LEAD_TIME_PADDING_AND_UNDERSTATEMENT"
    if not receipts:
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason="NO_SOURCE:receipts")
    if materiality_pct is None:
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason="NO_MATERIALITY_THRESHOLD")
    if not isinstance(materiality_pct, Decimal) or not materiality_pct.is_finite() or materiality_pct <= _ZERO:
        raise ValueError(f"materiality_pct must be finite Decimal > 0, got {materiality_pct!r}")

    has_declared = any(_parse_decimal(r.get("declared_lead_time_days")) is not None for r in receipts)
    has_measured = any(_measured_lead_time_for_row(r) is not None for r in receipts)
    if not has_declared or not has_measured:
        missing = []
        if not has_declared:
            missing.append("receipts.declared_lead_time_days")
        if not has_measured:
            missing.append("receipts.measured_lead_time(order_date/receipt_date)")
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason=f"NO_COLUMN:{','.join(missing)}")

    audits = audit_supplier_lead_times(receipts, materiality_pct=materiality_pct)
    if not audits:
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason="INSUFFICIENT_MEASURED_DELIVERIES")

    rows: list[tuple[str, str, str]] = []
    evaluated = sum(a.deliveries for a in audits)
    for a in audits:
        if a.classification == "ALIGNED":
            continue
        mean_str = format(a.measured_mean_days.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
        decl_str = format(a.declared_mean_days.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
        p90_str = format(a.measured_p90_days.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
        gap_str = format(a.lead_time_gap_days.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "+f")
        std_str = (
            format(a.measured_std_days.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
            if a.measured_std_days is not None
            else "None"
        )
        detail = (
            f"supplier {a.supplier} ({a.deliveries} deliveries): declared {decl_str}d vs "
            f"measured mean {mean_str}d (p90 {p90_str}d, std {std_str}d, gap {gap_str}d); "
            f"skus={','.join(a.skus) or '-'}"
        )
        rows.append((f"supplier:{a.supplier}", a.classification, detail))

    metrics = (
        ("suppliers_audited", str(len(audits))),
        ("padding_count", str(sum(1 for a in audits if a.classification == "LEAD_TIME_PADDING"))),
        ("understatement_count", str(sum(1 for a in audits if a.classification == "LEAD_TIME_UNDERSTATEMENT"))),
    )
    return NegotiationAssertionResult(
        name=name,
        status=VIOLATIONS if rows else CLEAN,
        rows=tuple(rows),
        evaluated=evaluated,
        summary_metrics=metrics,
    )


# ── NEG_L0_3: Supplier Concentration & Hold-Up Exposure ───────────────────────


def check_supplier_concentration_holdup(
    spend_records: Sequence[Mapping[str, object]] | None,
    *,
    concentration_cap_pct: Decimal | None = Decimal("0.70"),
    kraljic_by_sku: Mapping[str, str] | None = None,
    qualified_alternates_by_sku: Mapping[str, int] | None = None,
) -> NegotiationAssertionResult:
    """NEG_L0_3_SUPPLIER_CONCENTRATION_HOLDUP: spend share + single-source hold-up risk."""
    name = "NEG_L0_3_SUPPLIER_CONCENTRATION_HOLDUP"
    if not spend_records:
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason="NO_SOURCE:spend_records")
    if concentration_cap_pct is None:
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason="NO_CONCENTRATION_CAP")
    if (
        not isinstance(concentration_cap_pct, Decimal)
        or not concentration_cap_pct.is_finite()
        or not (_ZERO < concentration_cap_pct <= _ONE)
    ):
        raise ValueError(f"concentration_cap_pct must be Decimal in (0, 1], got {concentration_cap_pct!r}")

    sku_supplier_spend: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    sku_quadrant: dict[str, str] = dict(kraljic_by_sku or {})
    sku_alts: dict[str, int] = dict(qualified_alternates_by_sku or {})
    evaluated = 0
    total_spend_e6 = 0

    for row in spend_records:
        sku = str(row.get("sku") or row.get("product_id") or "").strip()
        supplier = str(row.get("supplier_key") or row.get("vendor_key") or row.get("supplier") or "").strip()
        amt_e6 = _parse_price_e6(row, key_e6="amount_e6", key_dec="amount")
        if amt_e6 is None:
            amt_e6 = _parse_price_e6(row, key_e6="spend_e6", key_dec="spend")
        if not sku or not supplier or amt_e6 is None or amt_e6 < 0:
            continue
        sku_supplier_spend[sku][supplier] += amt_e6
        total_spend_e6 += amt_e6
        evaluated += 1
        if "kraljic_quadrant" in row and row["kraljic_quadrant"] and sku not in sku_quadrant:
            sku_quadrant[sku] = str(row["kraljic_quadrant"]).strip().lower()
        if "qualified_alternates" in row and row["qualified_alternates"] is not None and sku not in sku_alts:
            sku_alts[sku] = int(row["qualified_alternates"])

    if evaluated == 0 or total_spend_e6 <= 0:
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason="ZERO_EVALUABLE_SPEND")

    rows: list[tuple[str, str, str]] = []
    reconciled_spend_e6 = 0
    for sku, sup_map in sorted(sku_supplier_spend.items()):
        sku_total = sum(sup_map.values())
        reconciled_spend_e6 += sku_total
        if sku_total <= 0:
            continue
        quadrant = sku_quadrant.get(sku, "").lower()
        distinct_sups = len([s for s, v in sup_map.items() if v > 0])
        alts = sku_alts.get(sku)

        # Single-source hold-up exposure on Kraljic bottleneck / strategic
        if quadrant in _CRITICAL_QUADRANTS and (distinct_sups < 2 or (alts is not None and alts < 2)):
            alt_txt = f", qualified_alternates={alts}" if alts is not None else ""
            rows.append(
                (
                    f"sku:{sku}",
                    "HOLDUP_SINGLE_SOURCE_CRITICAL",
                    f"sku {sku} in Kraljic {quadrant!r} has {distinct_sups} active supplier(s){alt_txt}; "
                    f"total spend {_fmt_e6(sku_total)}",
                )
            )

        for sup, amt in sorted(sup_map.items()):
            share = EXACT_CTX.divide(Decimal(amt), Decimal(sku_total))
            if share > concentration_cap_pct:
                share_pct = format(EXACT_CTX.multiply(share, Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")
                cap_pct = format(
                    EXACT_CTX.multiply(concentration_cap_pct, Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                    "f",
                )
                rows.append(
                    (
                        f"sku:{sku} supplier:{sup}",
                        "SUPPLIER_CONCENTRATION_EXCEEDED",
                        f"supplier {sup} holds {share_pct}% of sku {sku} spend ({_fmt_e6(amt)} / {_fmt_e6(sku_total)}) "
                        f"> cap {cap_pct}%",
                    )
                )

    assert reconciled_spend_e6 == total_spend_e6
    metrics = (
        ("skus_evaluated", str(len(sku_supplier_spend))),
        ("total_spend_e6", str(total_spend_e6)),
        ("conservation_delta_e6", str(reconciled_spend_e6 - total_spend_e6)),
    )
    return NegotiationAssertionResult(
        name=name,
        status=VIOLATIONS if rows else CLEAN,
        rows=tuple(rows),
        evaluated=evaluated,
        summary_metrics=metrics,
    )


# ── NEG_L0_4: Cumulative Iterative Split-PO (anti-Kurakin) & Phantom Anchors ──


def _aggregate_orders_by_supplier_currency(
    po_orders: Sequence[Mapping[str, object]],
) -> dict[tuple[str, str], list[tuple[str, date, int]]]:
    po_agg: dict[tuple[str, str, str], tuple[date, int]] = {}
    for row in po_orders:
        po_key = str(row.get("po_key") or row.get("po_id") or "").strip()
        supplier = str(row.get("supplier_key") or row.get("vendor_key") or row.get("supplier") or "").strip()
        currency = str(row.get("currency") or "USD").strip().upper()
        day = _parse_iso_day(row.get("created_date") or row.get("order_date"))
        amt = _parse_price_e6(row, key_e6="amount_e6", key_dec="amount")
        if not po_key or not supplier or day is None or amt is None:
            continue
        key = (po_key, supplier, currency)
        if key in po_agg:
            prev_day, prev_amt = po_agg[key]
            po_agg[key] = (min(prev_day, day), prev_amt + amt)
        else:
            po_agg[key] = (day, amt)

    by_sup_curr: dict[tuple[str, str], list[tuple[str, date, int]]] = defaultdict(list)
    for (po_key, supplier, currency), (day, total) in po_agg.items():
        by_sup_curr[(supplier, currency)].append((po_key, day, total))
    return by_sup_curr


def _collect_split_runs_for_group(
    supplier: str,
    currency: str,
    orders: list[tuple[str, date, int]],
    threshold: int,
    split_window_days: int,
    split_ceiling: Decimal,
    scope_day: date | None,
) -> list[tuple[str, str, str]]:
    top = EXACT_CTX.multiply(Decimal(threshold), split_ceiling)
    runs: list[list[tuple[str, date, int]]] = []
    for order in orders:
        if order[2] < threshold:
            if runs and (order[1] - runs[-1][-1][1]).days <= split_window_days:
                runs[-1].append(order)
            else:
                runs.append([order])

    out: list[tuple[str, str, str]] = []
    for run in runs:
        total = sum(o[2] for o in run)
        if len(run) >= 2 and Decimal(threshold) <= Decimal(total) < top:
            detail = (
                f"supplier {supplier} ({currency}): {len(run)} iterative POs below threshold "
                f"{_fmt_e6(threshold)}, each within {split_window_days}d of prior, cumulative "
                f"{_fmt_e6(total)} (< {split_ceiling}x ceiling)"
            )
            out.extend(
                (f"po:{po_key}", "ITERATIVE_SPLIT_PO", detail)
                for po_key, d, _ in run
                if scope_day is None or d >= scope_day
            )
    return out


def detect_iterative_split_pos(
    po_orders: Sequence[Mapping[str, object]],
    *,
    split_threshold_e6: Mapping[str, int],
    split_window_days: int = 3,
    split_ceiling: Decimal = Decimal("2.0"),
    in_scope_from: str | None = None,
) -> tuple[list[tuple[str, str, str]], int]:
    """Detect cumulative iterative split-PO runs (anti-Kurakin multi-step evasion)."""
    if isinstance(split_window_days, bool) or not isinstance(split_window_days, int) or split_window_days < 0:
        raise ValueError("split_window_days must be int >= 0")
    if not isinstance(split_ceiling, Decimal) or not split_ceiling.is_finite() or split_ceiling <= _ONE:
        raise ValueError("split_ceiling must be finite Decimal > 1")

    scope_day = _parse_iso_day(in_scope_from) if in_scope_from is not None else None
    by_sup_curr = _aggregate_orders_by_supplier_currency(po_orders)

    rows: list[tuple[str, str, str]] = []
    orders_in_scope = 0
    for (supplier, currency), orders in sorted(by_sup_curr.items()):
        orders.sort(key=lambda o: (o[1], o[0]))
        orders_in_scope += sum(1 for _, d, _ in orders if scope_day is None or d >= scope_day)
        if currency in split_threshold_e6:
            rows.extend(
                _collect_split_runs_for_group(
                    supplier, currency, orders, split_threshold_e6[currency],
                    split_window_days, split_ceiling, scope_day,
                )
            )
    return rows, orders_in_scope


def detect_phantom_anchors(
    quotes: Sequence[Mapping[str, object]],
    agreed_prices: Sequence[Mapping[str, object]],
    *,
    anchor_tolerance_pct: Decimal = Decimal("0.05"),
) -> tuple[list[tuple[str, str, str]], int]:
    """Compare claimed negotiation initial anchors and negotiated prices against historical agreed_prices."""
    if not isinstance(anchor_tolerance_pct, Decimal) or not anchor_tolerance_pct.is_finite() or anchor_tolerance_pct < _ZERO:
        raise ValueError("anchor_tolerance_pct must be finite Decimal >= 0")

    # Index historical agreed prices by (sku, currency)
    agreed_by_sku_curr: dict[tuple[str, str], list[tuple[str, int, date | None, date | None]]] = defaultdict(list)
    for ag in agreed_prices:
        sku = str(ag.get("sku") or ag.get("product_id") or "").strip()
        sup = str(ag.get("supplier_key") or ag.get("vendor_key") or ag.get("supplier") or "").strip()
        curr = str(ag.get("currency") or "USD").strip().upper()
        price_e6 = _parse_price_e6(ag)
        v_from = _parse_iso_day(ag.get("valid_from"))
        v_to = _parse_iso_day(ag.get("valid_to"))
        if sku and price_e6 is not None:
            agreed_by_sku_curr[(sku, curr)].append((sup, price_e6, v_from, v_to))

    rows: list[tuple[str, str, str]] = []
    joined = 0
    factor = EXACT_CTX.add(_ONE, anchor_tolerance_pct)

    for idx, q in enumerate(quotes):
        sku = str(q.get("sku") or q.get("product_id") or "").strip()
        sup = str(q.get("supplier_key") or q.get("vendor_key") or q.get("supplier") or "").strip()
        curr = str(q.get("currency") or "USD").strip().upper()
        q_ref = str(q.get("quote_key") or q.get("po_key") or f"quote:{idx + 1}").strip()
        q_day = _parse_iso_day(q.get("quote_date") or q.get("created_date"))
        anchor_e6 = _parse_price_e6(q, key_e6="initial_anchor_price_e6", key_dec="initial_anchor_price")
        neg_e6 = _parse_price_e6(q, key_e6="negotiated_price_e6", key_dec="negotiated_price")
        if neg_e6 is None:
            neg_e6 = _parse_price_e6(q, key_e6="unit_price_e6", key_dec="unit_price")
        if not sku or (anchor_e6 is None and neg_e6 is None):
            continue

        candidates = agreed_by_sku_curr.get((sku, curr), [])
        in_force = [
            (ag_sup, ag_p)
            for ag_sup, ag_p, vf, vt in candidates
            if q_day is None or ((vf is None or vf <= q_day) and (vt is None or q_day <= vt))
        ]
        if not in_force:
            continue

        # Prefer exact supplier historical agreement, else minimum market agreed reference for the SKU
        same_sup = [p for ag_sup, p in in_force if ag_sup == sup]
        ref_agreed_e6 = min(same_sup) if same_sup else min(p for _, p in in_force)
        joined += 1

        max_allowed = EXACT_CTX.multiply(Decimal(ref_agreed_e6), factor)
        if anchor_e6 is not None and Decimal(anchor_e6) > max_allowed:
            rows.append(
                (
                    f"quote:{q_ref}",
                    "PHANTOM_ANCHOR",
                    f"sku {sku} ({sup}, {curr}): initial anchor {_fmt_e6(anchor_e6)} exceeds historical "
                    f"agreed price {_fmt_e6(ref_agreed_e6)} by > {anchor_tolerance_pct:.2%}",
                )
            )
        if (
            anchor_e6 is not None
            and neg_e6 is not None
            and neg_e6 < anchor_e6
            and Decimal(neg_e6) > max_allowed
        ):
            rows.append(
                (
                    f"quote:{q_ref}",
                    "PHANTOM_SAVINGS_ABOVE_AGREED",
                    f"sku {sku} ({sup}, {curr}): claimed saving from {_fmt_e6(anchor_e6)} to {_fmt_e6(neg_e6)} "
                    f"remains above historical agreed price {_fmt_e6(ref_agreed_e6)}",
                )
            )

    return rows, joined


def check_iterative_split_and_phantom_anchor(
    *,
    po_orders: Sequence[Mapping[str, object]] | None = None,
    quotes: Sequence[Mapping[str, object]] | None = None,
    agreed_prices: Sequence[Mapping[str, object]] | None = None,
    split_threshold_e6: Mapping[str, int] | None = None,
    split_window_days: int = 3,
    split_ceiling: Decimal = Decimal("2.0"),
    anchor_tolerance_pct: Decimal = Decimal("0.05"),
    in_scope_from: str | None = None,
) -> NegotiationAssertionResult:
    """NEG_L0_4_ITERATIVE_SPLIT_AND_PHANTOM_ANCHOR.

    STRICT INVARIANT (P-NEG-1): returns ``NOT_EVALUABLE(reason="NO_AGREED_PRICES")``
    whenever ``agreed_prices`` is ``None`` or empty — never emits ``CLEAN`` without
    an agreed-price baseline.
    """
    name = "NEG_L0_4_ITERATIVE_SPLIT_AND_PHANTOM_ANCHOR"
    if not agreed_prices:
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason="NO_AGREED_PRICES")

    rows: list[tuple[str, str, str]] = []
    evaluated_orders = 0
    evaluated_quotes = 0

    if po_orders and split_threshold_e6:
        split_rows, evaluated_orders = detect_iterative_split_pos(
            po_orders,
            split_threshold_e6=split_threshold_e6,
            split_window_days=split_window_days,
            split_ceiling=split_ceiling,
            in_scope_from=in_scope_from,
        )
        rows.extend(split_rows)

    quote_source = quotes if quotes is not None else po_orders
    if quote_source:
        anchor_rows, evaluated_quotes = detect_phantom_anchors(
            quote_source,
            agreed_prices,
            anchor_tolerance_pct=anchor_tolerance_pct,
        )
        rows.extend(anchor_rows)

    total_evaluated = evaluated_orders + evaluated_quotes
    if not rows and ((quotes and evaluated_quotes == 0) or total_evaluated == 0):
        return NegotiationAssertionResult(name, NOT_EVALUABLE, reason="NO_JOINED_AGREED_BASELINE")

    metrics = (
        ("orders_checked_for_splits", str(evaluated_orders)),
        ("quotes_joined_to_agreed_prices", str(evaluated_quotes)),
    )
    return NegotiationAssertionResult(
        name=name,
        status=VIOLATIONS if rows else CLEAN,
        rows=tuple(rows),
        evaluated=total_evaluated,
        summary_metrics=metrics,
    )


def run_negotiation_level0_audit(
    *,
    po_lines: Sequence[Mapping[str, object]] | None = None,
    receipts: Sequence[Mapping[str, object]] | None = None,
    spend_records: Sequence[Mapping[str, object]] | None = None,
    po_orders: Sequence[Mapping[str, object]] | None = None,
    quotes: Sequence[Mapping[str, object]] | None = None,
    agreed_prices: Sequence[Mapping[str, object]] | None = None,
    dispersion_threshold_pct: Decimal | None = Decimal("0.10"),
    lead_time_materiality_pct: Decimal | None = Decimal("0.10"),
    concentration_cap_pct: Decimal | None = Decimal("0.70"),
    kraljic_by_sku: Mapping[str, str] | None = None,
    qualified_alternates_by_sku: Mapping[str, int] | None = None,
    split_threshold_e6: Mapping[str, int] | None = None,
    split_window_days: int = 3,
    split_ceiling: Decimal = Decimal("2.0"),
    anchor_tolerance_pct: Decimal = Decimal("0.05"),
    in_scope_from: str | None = None,
) -> dict[str, NegotiationAssertionResult]:
    """Run all four NEG_L0_1..4 forensic assertions deterministically."""
    results = (
        check_price_dispersion(po_lines, dispersion_threshold_pct=dispersion_threshold_pct),
        check_lead_time_padding_and_understatement(receipts, materiality_pct=lead_time_materiality_pct),
        check_supplier_concentration_holdup(
            spend_records,
            concentration_cap_pct=concentration_cap_pct,
            kraljic_by_sku=kraljic_by_sku,
            qualified_alternates_by_sku=qualified_alternates_by_sku,
        ),
        check_iterative_split_and_phantom_anchor(
            po_orders=po_orders if po_orders is not None else po_lines,
            quotes=quotes,
            agreed_prices=agreed_prices,
            split_threshold_e6=split_threshold_e6,
            split_window_days=split_window_days,
            split_ceiling=split_ceiling,
            anchor_tolerance_pct=anchor_tolerance_pct,
            in_scope_from=in_scope_from,
        ),
    )
    return {res.name: res for res in results}


def audit_results_sha256(results: Mapping[str, NegotiationAssertionResult]) -> str:
    """Deterministic SHA-256 fingerprint of Level-0 audit results for blind reproducibility."""
    canonical = [
        {
            "name": name,
            "status": res.status,
            "reason": res.reason,
            "evaluated": res.evaluated,
            "rows": list(res.rows),
            "summary_metrics": list(res.summary_metrics),
        }
        for name, res in sorted(results.items())
    ]
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
