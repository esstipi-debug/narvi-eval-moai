"""Fail-closed Phase 0 confounder screening, Level-0 CSV/ZIP inspection, MECE $0.00 GL bridge, and KC1-KC5."""

from __future__ import annotations

import csv
import io
import zipfile
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path, PurePosixPath, PureWindowsPath

from erp_control_seam.adapters.level0.p2p_assertions import CLEAN, NOT_EVALUABLE, VIOLATIONS
from erp_control_seam.adapters.level0.parsing import MAX_COLUMNS, MAX_SOURCE_BYTES
from erp_control_seam.adapters.money import MoneyError
from erp_control_seam.crypto import canonical_hash

from .physics import EXACT_CTX, to_exact_decimal

REQUIRED_PHASE0_TABLES = frozenset({"bom", "issues", "valuation", "gl", "release_snapshot", "audit_trail"})
MRO_13_HEADER = (
    "date", "job_id", "sku", "quantity", "processing_time", "due_in", "on_hand",
    "system_qty", "physical_qty", "daily_demand", "unit_cost", "days_since_last_sale", "bodega",
)
FOURTU_14_HEADER = (
    "Case ID", "Activity", "Resource", "Start Timestamp", "Complete Timestamp", "Span",
    "Work Order Qty", "Part Desc.", "Worker ID", "Report Type",
    "Qty Completed", "Qty Rejected", "Qty for MRB", "Rework",
)
MECE_PRIORITY = ("F5", "F1", "F2", "F3", "F4")
BUCKET_ALERT_MAP = {
    "F5": "F5_CONFIRMED_VARIANCE_DISTORTION",
    "F1": "F1_CONFIRMED_ZOMBIE",
    "F2": "F2_INCOMPLETE_KIT",
    "F3": "F3_CONFIRMED_BOM_DRIFT",
    "F4": "F4_CONFIRMED_LTS_NERVOUSNESS",
}
VALID_PLACEBO_CODES = frozenset({"P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8"})
ALLOWED_CODP_CLASSES = frozenset({"C", "H", "E", "G", "A", "D", "F", "B", "I", "ATO", "ETO"})
UNFREEZED_CONCURRENT_CLASSES = frozenset({"C", "H", "E", "G"})
PHASED_RELEASE_CLASSES = frozenset({"A", "D", "F", "B", "I"})
EXCEL_EXTS = frozenset({".xlsx", ".xlsm", ".xls"})
FOREIGN_SEPS = (";", "\t", "|")
TIMESTAMP_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y/%m/%d %H:%M:%S.%f")


class Level0InspectionError(ValueError):
    """Fail-closed inspection error carrying an explicit machine-readable reason code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def _is_nonbool_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _share_in_unit_interval(value: object) -> Decimal | None:
    try:
        dec = to_exact_decimal(value)
    except MoneyError:
        return None
    if dec < Decimal("0") or dec > Decimal("1"):
        return None
    return dec


@dataclass(frozen=True)
class Phase0Snapshot:
    present_tables: frozenset[str]
    audit_trail_complete: bool
    backflush_zero_issue: bool = False
    ml_closing_incomplete: bool = False
    periodic_valuation_unlinked: bool = False
    subcontract_maquila_active: bool = False
    phantom_unexploded: bool = False
    eco_unversioned: bool = False
    reval_or_cutoff_without_move: bool = False
    auto_counter_unreliable: bool = False
    batch_id_absent: bool = False
    midnight_starts: int = 0
    same_timestamp_ties: int = 0
    midnight_valid_closes: int = 0
    circular_checks_5_passed: bool = False
    window_truncated: bool = False
    not_evaluable_wip_share: Decimal = Decimal("0")
    not_evaluable_order_share: Decimal = Decimal("0")
    completeness_share: Decimal = Decimal("1")


@dataclass(frozen=True)
class Phase0Result:
    status: str
    guards: tuple[str, ...]
    f5_reval_screening_flagged: bool = False


def _collect_confounder_guards(snapshot: Phase0Snapshot) -> list[str]:
    checks = (
        (snapshot.backflush_zero_issue, "INSUFFICIENT_BACKFLUSH_ZERO"),
        (snapshot.phantom_unexploded, "PHANTOM_STRUCTURE_NOT_EVALUABLE"),
        (snapshot.subcontract_maquila_active, "SUBCONTRACT_MAQUILA_NOT_EVALUABLE"),
        (snapshot.eco_unversioned, "BOM_ECO_UNVERSIONED_NOT_EVALUABLE"),
        (snapshot.ml_closing_incomplete, "ML_CLOSING_INCOMPLETE"),
        (snapshot.periodic_valuation_unlinked, "PERIODIC_VALUATION_UNLINKED"),
        (snapshot.auto_counter_unreliable, "UNRELIABLE_COUNT_INSTRUMENT"),
        (snapshot.batch_id_absent, "BATCH_ID_ABSENT"),
    )
    return [code for flag, code in checks if flag]


def screen_phase0(snapshot: Phase0Snapshot) -> Phase0Result:
    """Screen Phase 0 ERP schema, 6 native confounders, KC3 coverage, and Tax circular timestamp gate."""
    counts = (snapshot.midnight_starts, snapshot.same_timestamp_ties, snapshot.midnight_valid_closes)
    wip_s = _share_in_unit_interval(snapshot.not_evaluable_wip_share)
    ord_s = _share_in_unit_interval(snapshot.not_evaluable_order_share)
    comp_s = _share_in_unit_interval(snapshot.completeness_share)
    if (
        not isinstance(snapshot.present_tables, (set, frozenset))
        or any(not _is_nonbool_int(c) or c < 0 for c in counts)
        or wip_s is None
        or ord_s is None
        or comp_s is None
    ):
        return Phase0Result(NOT_EVALUABLE, ("INVALID_PHASE0_INPUT",))
    guards: list[str] = []
    if "audit_trail" not in snapshot.present_tables or not snapshot.audit_trail_complete:
        guards.append("AUDIT_TRAIL_NOT_EVALUABLE")
    if not (REQUIRED_PHASE0_TABLES - {"audit_trail"}) <= snapshot.present_tables:
        guards.append("MISSING_BOM_AND_GL_TABLES")
    if wip_s > Decimal("0.40") or ord_s > Decimal("0.50") or comp_s < Decimal("0.60"):
        guards.append("KC3_BLOCK_N2")
    guards.extend(_collect_confounder_guards(snapshot))
    # ponytail: full Rao/Dip/vonMises/Watson/IG tests need scipy/numpy; stdlib Phase 0 requires precomputed bools.
    if snapshot.same_timestamp_ties > 0:
        guards.append("TIME_TIE_NOT_EVALUABLE")
    if snapshot.midnight_starts > 0 and not snapshot.circular_checks_5_passed:
        guards.extend(("TIME_TIE_NOT_EVALUABLE", "INTENT_NOT_EVALUABLE"))
    if snapshot.window_truncated:
        guards.append("TRUNCATED_WINDOW_BOUNDARY")
    unique_guards = tuple(dict.fromkeys(guards))
    status = CLEAN if not unique_guards else NOT_EVALUABLE
    return Phase0Result(status, unique_guards, f5_reval_screening_flagged=snapshot.reval_or_cutoff_without_move)


@dataclass(frozen=True)
class Level0InspectionResult:
    status: str
    schema_kind: str
    reason: str
    total_rows: int
    f1_f5_status: dict[str, str]
    f1_f5_reasons: dict[str, str]
    ira: Decimal | None = None
    book_bias_pct: Decimal | None = None
    distinct_cases: int | None = None
    midnight_starts: int | None = None
    missing_final_inspection: int | None = None
    fi_shortfall_cases: int | None = None
    case_wide_shortfall_cases: int | None = None


def _validate_zip_member(name: str) -> None:
    posix = PurePosixPath(name)
    win = PureWindowsPath(name)
    if (
        not name
        or name.startswith(("/", "\\"))
        or posix.is_absolute()
        or win.is_absolute()
        or bool(win.drive)
        or ".." in posix.parts
        or ".." in win.parts
    ):
        raise Level0InspectionError("ZIP_PATH_TRAVERSAL", f"Unsafe zip member path: {name!r}.")


def _pick_zip_member(zf: zipfile.ZipFile, zip_member: str | None) -> zipfile.ZipInfo:
    for info in zf.infolist():
        _validate_zip_member(info.filename)
    if zip_member is not None:
        _validate_zip_member(zip_member)
        try:
            info = zf.getinfo(zip_member)
        except KeyError as missing:
            raise Level0InspectionError("ZIP_MEMBER_NOT_FOUND", f"{zip_member!r} missing from zip.") from missing
        if info.is_dir():
            raise Level0InspectionError("SOURCE_IS_DIRECTORY", f"{zip_member!r} is a directory.")
        return info
    candidates = [
        info for info in zf.infolist()
        if not info.is_dir() and Path(info.filename).suffix.lower() in {".csv", ".txt"}
    ]
    if len(candidates) != 1:
        raise Level0InspectionError("ZIP_AMBIGUOUS_MEMBERS", f"Expected 1 CSV/TXT in zip, found {len(candidates)}.")
    return candidates[0]


def _read_zip_bytes(src: Path, zip_member: str | None) -> bytes:
    try:
        with zipfile.ZipFile(src) as zf:
            info = _pick_zip_member(zf, zip_member)
            if info.file_size > MAX_SOURCE_BYTES:
                raise Level0InspectionError("SOURCE_TOO_LARGE", f"{info.filename} exceeds {MAX_SOURCE_BYTES} bytes.")
            with zf.open(info, "r") as handle:
                raw = handle.read(MAX_SOURCE_BYTES + 1)
    except zipfile.BadZipFile as corrupt:
        raise Level0InspectionError("ZIP_CORRUPT", f"{src.name} is not a valid zip archive.") from corrupt
    except (RuntimeError, NotImplementedError) as unsup:
        raise Level0InspectionError("ZIP_UNSUPPORTED", f"{src.name} entry unsupported or encrypted.") from unsup
    if len(raw) > MAX_SOURCE_BYTES:
        raise Level0InspectionError("SOURCE_TOO_LARGE", f"{src.name} decompressed above {MAX_SOURCE_BYTES} bytes.")
    return raw


def _read_source_text(path: str | Path, zip_member: str | None) -> str:
    src = Path(path)
    if not src.exists():
        raise Level0InspectionError("SOURCE_NOT_FOUND", f"{src} does not exist.")
    if src.is_dir():
        raise Level0InspectionError("SOURCE_IS_DIRECTORY", f"{src} is a directory.")
    ext = src.suffix.lower()
    if ext in EXCEL_EXTS:
        raise Level0InspectionError("EXCEL_NOT_READ", f"{src.name}: export as UTF-8 CSV.")
    if ext == ".zip":
        raw = _read_zip_bytes(src, zip_member)
    elif ext in {".csv", ".txt"}:
        if src.stat().st_size > MAX_SOURCE_BYTES:
            raise Level0InspectionError("SOURCE_TOO_LARGE", f"{src.name} exceeds {MAX_SOURCE_BYTES} bytes.")
        raw = src.read_bytes()
    else:
        raise Level0InspectionError("SOURCE_FORMAT_UNKNOWN", f"Unsupported extension {ext!r}.")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as bad_enc:
        raise Level0InspectionError("SOURCE_NOT_UTF8", f"Not UTF-8: {bad_enc.reason}.") from bad_enc


def _parse_csv_rows(text: str) -> tuple[list[str], list[list[str]]]:
    if not text.strip():
        raise Level0InspectionError("SOURCE_EMPTY", "Source contains no data.")
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        header = [cell.strip() for cell in next(reader, [])]
        rows = [row for row in reader if any(cell.strip() for cell in row)]
    except csv.Error as broken:
        raise Level0InspectionError("SOURCE_UNREADABLE", f"Malformed CSV: {broken}.") from broken
    if not header or not rows:
        raise Level0InspectionError("SOURCE_EMPTY", "CSV header or data rows are empty.")
    if len(header) == 1 and any(sep in header[0] for sep in FOREIGN_SEPS):
        raise Level0InspectionError("FOREIGN_SEPARATOR", "Non-comma delimiter detected in single-column header.")
    if len(header) > MAX_COLUMNS:
        raise Level0InspectionError("SOURCE_TOO_WIDE", f"Header has {len(header)} > {MAX_COLUMNS} columns.")
    if len(set(header)) != len(header):
        raise Level0InspectionError("DUPLICATE_HEADER", "CSV contains duplicate column names.")
    for idx, row in enumerate(rows, start=2):
        if len(row) != len(header):
            raise Level0InspectionError("ROW_SHAPE_INVALID", f"Row {idx} has {len(row)} != {len(header)} cells.")
    return header, rows


def _parse_cell_decimal(cell: str, field_name: str) -> Decimal:
    try:
        return to_exact_decimal(cell.strip())
    except MoneyError as bad:
        raise Level0InspectionError("MALFORMED_CELL", f"Invalid decimal in {field_name}: {cell!r}.") from bad


def _parse_timestamp(text: str) -> datetime:
    cleaned = text.strip()
    for fmt in TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    raise Level0InspectionError("MALFORMED_CELL", f"Invalid timestamp: {text!r}.")


def _parse_mro_date(text: str) -> datetime:
    cleaned = text.strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    raise Level0InspectionError("MALFORMED_CELL", f"Invalid MRO date: {text!r}.")


def _validate_mro_row(row: list[str], seen_keys: set[tuple[str, str, str, str]]) -> tuple[Decimal, Decimal]:
    key = (row[0].strip(), row[1].strip(), row[2].strip(), row[12].strip())
    if any(not part for part in key):
        raise Level0InspectionError("MALFORMED_CELL", f"Empty MRO key in {key}.")
    if key in seen_keys:
        raise Level0InspectionError("DUPLICATE_ROW_CONFLICT", f"Duplicate MRO key {key}.")
    seen_keys.add(key)
    _parse_mro_date(row[0])
    for col_idx, name in (
        (3, "quantity"), (4, "processing_time"), (5, "due_in"),
        (6, "on_hand"), (9, "daily_demand"), (11, "days_since_last_sale"),
    ):
        if _parse_cell_decimal(row[col_idx], name) < Decimal("0"):
            raise Level0InspectionError("MALFORMED_CELL", f"Negative {name} in row {key}.")
    sys_qty = _parse_cell_decimal(row[7], "system_qty")
    phys_qty = _parse_cell_decimal(row[8], "physical_qty")
    if _parse_cell_decimal(row[10], "unit_cost") < Decimal("0") or phys_qty < Decimal("0"):
        raise Level0InspectionError("MALFORMED_CELL", f"Negative unit_cost/physical_qty in row {key}.")
    return sys_qty, phys_qty


def _inspect_mro_13(rows: list[list[str]], tol_u: Decimal, tol_p: Decimal) -> Level0InspectionResult:
    seen_keys: set[tuple[str, str, str, str]] = set()
    within = 0
    sys_pos_sum = Decimal("0")
    var_pos_sum = Decimal("0")
    for row in rows:
        sys_qty, phys_qty = _validate_mro_row(row, seen_keys)
        var = phys_qty - sys_qty
        band = max(tol_u, EXACT_CTX.multiply(abs(sys_qty), tol_p))
        if abs(var) <= band:
            within += 1
        if sys_qty > Decimal("0"):
            sys_pos_sum += sys_qty
            var_pos_sum += var
    ira = EXACT_CTX.divide(Decimal(within), Decimal(len(rows)))
    bias = EXACT_CTX.divide(var_pos_sum, sys_pos_sum) if sys_pos_sum > Decimal("0") else None
    statuses = {k: NOT_EVALUABLE for k in MECE_PRIORITY}
    reasons = {k: ("INSUFFICIENT_PLAN_HISTORY" if k == "F4" else "MISSING_BOM_AND_GL_TABLES") for k in MECE_PRIORITY}
    return Level0InspectionResult(
        NOT_EVALUABLE, "MRO_13", "MISSING_BOM_AND_GL_TABLES", len(rows), statuses, reasons, ira=ira, book_bias_pct=bias
    )


def _inspect_4tu_14(rows: list[list[str]]) -> Level0InspectionResult:
    by_case: dict[str, list[tuple[str, Decimal, Decimal, Decimal, Decimal]]] = defaultdict(list)
    midnight = 0
    for row in rows:
        case_id = row[0].strip()
        if not case_id:
            raise Level0InspectionError("MALFORMED_CELL", "Empty Case ID in 4TU row.")
        start_dt = _parse_timestamp(row[3])
        _parse_timestamp(row[4])
        if start_dt.time() == time(0, 0, 0):
            midnight += 1
        wo_qty = _parse_cell_decimal(row[6], "Work Order Qty")
        comp = _parse_cell_decimal(row[10], "Qty Completed")
        rej = _parse_cell_decimal(row[11], "Qty Rejected")
        mrb = _parse_cell_decimal(row[12], "Qty for MRB")
        if wo_qty <= Decimal("0") or comp < Decimal("0") or rej < Decimal("0") or mrb < Decimal("0"):
            raise Level0InspectionError("MALFORMED_CELL", f"Invalid negative/zero qty in {case_id}.")
        by_case[case_id].append((row[1].strip(), wo_qty, comp, rej, mrb))
    missing_fi, fi_short, cw_short = _aggregate_4tu_cases(by_case)
    statuses = {k: NOT_EVALUABLE for k in MECE_PRIORITY}
    reasons = {k: ("INSUFFICIENT_PLAN_HISTORY" if k == "F4" else "MISSING_BOM_AND_GL_TABLES") for k in MECE_PRIORITY}
    return Level0InspectionResult(
        NOT_EVALUABLE, "4TU_LEVY", "MISSING_BOM_AND_GL_TABLES", len(rows), statuses, reasons,
        distinct_cases=len(by_case), midnight_starts=midnight, missing_final_inspection=missing_fi,
        fi_shortfall_cases=fi_short, case_wide_shortfall_cases=cw_short,
    )


def _aggregate_4tu_cases(
    by_case: dict[str, list[tuple[str, Decimal, Decimal, Decimal, Decimal]]],
) -> tuple[int, int, int]:
    missing_fi = 0
    fi_short = 0
    cw_short = 0
    for case_id, ops in by_case.items():
        if len({op[1] for op in ops}) > 1:
            raise Level0InspectionError("MALFORMED_CELL", f"Inconsistent Work Order Qty in {case_id}.")
        fis = [op for op in ops if op[0].startswith("Final Inspection")]
        if not fis:
            missing_fi += 1
            continue
        wo = ops[0][1]
        fi_tot = sum((op[2] + op[3] + op[4] for op in fis), Decimal("0"))
        cw_tot = sum((op[2] for op in fis), Decimal("0")) + sum((op[3] + op[4] for op in ops), Decimal("0"))
        if fi_tot < wo:
            fi_short += 1
        if cw_tot < wo:
            cw_short += 1
    return missing_fi, fi_short, cw_short


def inspect_level0_csv(
    path: str | Path,
    zip_member: str | None = None,
    *,
    tolerance_units: Decimal = Decimal("0"),
    tolerance_pct: Decimal = Decimal("0"),
) -> Level0InspectionResult:
    """Inspect Level-0 CSV or ZIP archive fail-closed across MRO 13-col and 4TU Levy schemas."""
    tol_u = to_exact_decimal(tolerance_units)
    tol_p = to_exact_decimal(tolerance_pct)
    if tol_u < Decimal("0") or tol_p < Decimal("0"):
        raise Level0InspectionError("INVALID_TOLERANCE", "Tolerances must be >= 0.")
    text = _read_source_text(path, zip_member)
    header, rows = _parse_csv_rows(text)
    if tuple(header) == MRO_13_HEADER:
        return _inspect_mro_13(rows, tol_u, tol_p)
    norm_header = tuple(" ".join(col.split()) for col in header)
    if norm_header == FOURTU_14_HEADER:
        return _inspect_4tu_14(rows)
    statuses = {k: NOT_EVALUABLE for k in MECE_PRIORITY}
    reasons = {k: "UNKNOWN_LEVEL0_SCHEMA" for k in MECE_PRIORITY}
    return Level0InspectionResult(NOT_EVALUABLE, "UNKNOWN", "UNKNOWN_LEVEL0_SCHEMA", len(rows), statuses, reasons)


@dataclass(frozen=True)
class PeriodFlows:
    purchases: Decimal | None
    labor: Decimal | None
    oh: Decimal | None
    maquila: Decimal | None
    d_b1: Decimal | None
    d_b2: Decimal | None
    d_b3: Decimal | None
    d_b4: Decimal | None
    r1: Decimal | None
    r2: Decimal | None
    wacc_mem: Decimal | None = None


@dataclass(frozen=True)
class LedgerEntry:
    doc_id: str
    candidate_bucket: str
    distortion_amount: Decimal
    bs_delta: Decimal
    pnl_delta: Decimal
    masked_placebo: str | None = None


@dataclass(frozen=True)
class Tier1ReconciliationResult:
    status: str
    reason: str
    gl_delta: Decimal | None = None
    bucket_totals: dict[str, Decimal] | None = None
    alerts: tuple[str, ...] = ()
    intent_status: str = "INTENT_NOT_EVALUABLE"
    ledger_digest: str | None = None


def _parse_period_flows(flows: PeriodFlows, clean_amount: Decimal) -> tuple[Decimal, Decimal] | None:
    if not isinstance(flows, PeriodFlows):
        return None
    req = (
        flows.purchases, flows.labor, flows.oh, flows.maquila,
        flows.d_b1, flows.d_b2, flows.d_b3, flows.d_b4, flows.r1, flows.r2, clean_amount,
    )
    if any(val is None for val in req):
        return None
    if flows.wacc_mem is not None:
        to_exact_decimal(flows.wacc_mem)
    parsed = [to_exact_decimal(val) for val in req]
    inflows = sum(parsed[:4], Decimal("0"))
    bs_pnl = sum(parsed[4:10], Decimal("0"))
    return inflows - bs_pnl, bs_pnl


def _dedup_mece_entries(entries: Sequence[LedgerEntry]) -> tuple[str | None, list[LedgerEntry]]:
    grouped: dict[str, list[tuple[LedgerEntry, Decimal, Decimal, Decimal]]] = defaultdict(list)
    for entry in entries:
        if not isinstance(entry, LedgerEntry) or not isinstance(entry.doc_id, str) or not entry.doc_id.strip():
            return "INVALID_LEDGER_ENTRY", []
        if not isinstance(entry.candidate_bucket, str) or entry.candidate_bucket not in MECE_PRIORITY:
            return "INVALID_LEDGER_ENTRY", []
        if entry.masked_placebo is not None and (
            not isinstance(entry.masked_placebo, str) or entry.masked_placebo not in VALID_PLACEBO_CODES
        ):
            return "INVALID_PLACEBO_CODE", []
        try:
            dist = to_exact_decimal(entry.distortion_amount)
            bs_d = to_exact_decimal(entry.bs_delta)
            pnl_d = to_exact_decimal(entry.pnl_delta)
        except MoneyError:
            return "INVALID_LEDGER_ENTRY", []
        if dist < Decimal("0"):
            return "INVALID_LEDGER_ENTRY", []
        grouped[entry.doc_id.strip()].append((entry, dist, bs_d, pnl_d))
    return _resolve_priority_buckets(grouped)


def _resolve_priority_buckets(
    grouped: dict[str, list[tuple[LedgerEntry, Decimal, Decimal, Decimal]]],
) -> tuple[str | None, list[LedgerEntry]]:
    resolved: list[LedgerEntry] = []
    for doc_id in sorted(grouped):
        items = grouped[doc_id]
        sigs = {(dist, bs_d, pnl_d, item.masked_placebo) for item, dist, bs_d, pnl_d in items}
        if len(sigs) > 1:
            return "DUPLICATE_DOC_AMOUNT_CONFLICT", []
        winner = min(items, key=lambda pair: MECE_PRIORITY.index(pair[0].candidate_bucket))[0]
        resolved.append(
            LedgerEntry(
                doc_id,
                winner.candidate_bucket,
                to_exact_decimal(winner.distortion_amount),
                to_exact_decimal(winner.bs_delta),
                to_exact_decimal(winner.pnl_delta),
                winner.masked_placebo,
            )
        )
    return None, resolved


def reconcile_tier1_mece(
    period_flows: PeriodFlows,
    entries: Sequence[LedgerEntry],
    clean_explained_amount: Decimal,
    eps: Decimal = Decimal("0.01"),
) -> Tier1ReconciliationResult:
    """Enforce |$0.00| GL conservation, KC2 abort, and strict MECE F5->F1->F2->F3->F4 attribution."""
    eps_dec = to_exact_decimal(eps)
    if eps_dec < Decimal("0"):
        raise ValueError("INVALID_EPS")
    parsed = _parse_period_flows(period_flows, clean_explained_amount)
    if parsed is None:
        return Tier1ReconciliationResult(NOT_EVALUABLE, "MISSING_PERIOD_FLOWS")
    gl_delta, bs_pnl = parsed
    if abs(gl_delta) > eps_dec:
        return Tier1ReconciliationResult("ABORT_KC2", "GL_CONSERVATION_ABORT", gl_delta=gl_delta, bucket_totals={})
    err, resolved = _dedup_mece_entries(entries)
    if err is not None:
        return Tier1ReconciliationResult(NOT_EVALUABLE, err, gl_delta=gl_delta)
    entries_net = sum((e.bs_delta + e.pnl_delta for e in resolved), Decimal("0"))
    clean_dec = to_exact_decimal(clean_explained_amount)
    if abs((entries_net + clean_dec) - bs_pnl) > eps_dec:
        return Tier1ReconciliationResult("TIER1_ATTRIBUTION_MISMATCH", "TIER1_ATTRIBUTION_MISMATCH", gl_delta=gl_delta)
    totals = {b: Decimal("0") for b in MECE_PRIORITY}
    alerts: list[str] = []
    for entry in resolved:
        if entry.masked_placebo is None:
            totals[entry.candidate_bucket] += entry.distortion_amount
            alerts.append(BUCKET_ALERT_MAP[entry.candidate_bucket])
    unique_alerts = tuple(dict.fromkeys(alerts))
    digest = canonical_hash({
        "gl_delta": str(gl_delta),
        "totals": {k: str(v) for k, v in totals.items()},
        "alerts": list(unique_alerts),
    })
    status = VIOLATIONS if unique_alerts else CLEAN
    reason = "TIER1_DISTORTIONS_FOUND" if unique_alerts else "TIER1_CLEAN"
    return Tier1ReconciliationResult(status, reason, gl_delta, totals, unique_alerts, ledger_digest=digest)


@dataclass(frozen=True)
class ReleaseGateOrder:
    codp_class: str
    whole_order_gating: bool
    whole_order_atp_ok: bool
    asap_without_op_id: bool
    first_op_shortage: bool
    has_atp_snapshot_at_release: bool
    backflush_zero_issue: bool
    has_unexploded_phantom: bool
    has_time_tie_or_midnight_ambiguity: bool
    ahmadi_completeness: Decimal
    backfill_share: Decimal
    op_material_bound: bool
    active_slice_atp_ok: bool
    ec_frozen: bool
    van_ooijen_conservation_ok: bool
    unfreezed_concurrent_eco: bool


@dataclass(frozen=True)
class ReleaseGateResult:
    status: str
    reason: str


def _first_release_abstention(order: ReleaseGateOrder, ahmadi: Decimal, backfill: Decimal) -> str | None:
    checks = (
        (not order.has_atp_snapshot_at_release, "MISSING_ATP_SNAPSHOT"),
        (order.backflush_zero_issue, "INSUFFICIENT_BACKFLUSH_ZERO"),
        (order.has_unexploded_phantom, "PHANTOM_STRUCTURE_NOT_EVALUABLE"),
        (order.has_time_tie_or_midnight_ambiguity, "TIME_TIE_NOT_EVALUABLE"),
        (ahmadi < Decimal("0.60") or backfill > Decimal("0.05"), "INSUFFICIENT_PLAN_HISTORY"),
        (
            order.unfreezed_concurrent_eco
            or (order.codp_class in UNFREEZED_CONCURRENT_CLASSES and not order.ec_frozen),
            "BOM_ECO_UNVERSIONED_NOT_EVALUABLE",
        ),
    )
    for flag, code in checks:
        if flag:
            return code
    return None


def classify_release_gate(order: ReleaseGateOrder) -> ReleaseGateResult:
    """Classify order release into FULL_KIT, PHASED_OPERATION_KIT, LEGITIMATE_ETO_PHASED_RELEASE, CLEAN, or abstain."""
    if not isinstance(order, ReleaseGateOrder) or not isinstance(order.codp_class, str):
        return ReleaseGateResult(NOT_EVALUABLE, "INVALID_RELEASE_METRICS")
    ahmadi = _share_in_unit_interval(order.ahmadi_completeness)
    backfill = _share_in_unit_interval(order.backfill_share)
    if order.codp_class not in ALLOWED_CODP_CLASSES or ahmadi is None or backfill is None:
        return ReleaseGateResult(NOT_EVALUABLE, "INVALID_RELEASE_METRICS")
    abstain = _first_release_abstention(order, ahmadi, backfill)
    if abstain is not None:
        return ReleaseGateResult(NOT_EVALUABLE, abstain)
    if (
        (order.whole_order_gating and not order.whole_order_atp_ok)
        or order.asap_without_op_id
        or order.first_op_shortage
    ):
        return ReleaseGateResult("FULL_KIT_VIOLATION", "F2_INCOMPLETE_FULL_KIT")
    if order.whole_order_gating and order.whole_order_atp_ok and order.ec_frozen and order.van_ooijen_conservation_ok:
        return ReleaseGateResult(CLEAN, "WHOLE_ORDER_FULL_KIT_CLEAN")
    if order.codp_class in PHASED_RELEASE_CLASSES and order.op_material_bound:
        if not order.active_slice_atp_ok:
            return ReleaseGateResult("PHASED_OPERATION_KIT_VIOLATION", "F2_INCOMPLETE_OP_SLICE")
        if order.ec_frozen and order.van_ooijen_conservation_ok:
            return ReleaseGateResult("LEGITIMATE_ETO_PHASED_RELEASE", "ETO_PHASED_RELEASE_OK")
    return ReleaseGateResult(NOT_EVALUABLE, "RELEASE_PRECONDITIONS_INCOMPLETE")


@dataclass(frozen=True)
class KillCriteriaInput:
    placebo_fpr: Decimal
    hostile_blind_false_alarms: int
    gl_delta: Decimal
    not_evaluable_wip_share: Decimal
    not_evaluable_order_share: Decimal
    completeness_share: Decimal
    hours_saved: Decimal
    claims_f1_f5_on_4tu: bool
    verbal_outside_erp_share: Decimal
    gl_eps: Decimal = Decimal("0.01")


@dataclass(frozen=True)
class KillCriteriaReport:
    passed: bool
    triggered: tuple[str, ...]


def evaluate_kill_criteria(metrics: KillCriteriaInput) -> KillCriteriaReport:
    """Evaluate hard stop-ship gates KC1-KC5 fail-closed."""
    try:
        fpr = _share_in_unit_interval(metrics.placebo_fpr)
        wip_s = _share_in_unit_interval(metrics.not_evaluable_wip_share)
        ord_s = _share_in_unit_interval(metrics.not_evaluable_order_share)
        comp_s = _share_in_unit_interval(metrics.completeness_share)
        verb_s = _share_in_unit_interval(metrics.verbal_outside_erp_share)
        gl_delta = to_exact_decimal(metrics.gl_delta)
        hours_saved = to_exact_decimal(metrics.hours_saved)
        gl_eps = to_exact_decimal(metrics.gl_eps)
    except MoneyError:
        return KillCriteriaReport(False, ("KILL_INVALID_METRICS",))
    if (
        any(v is None for v in (fpr, wip_s, ord_s, comp_s, verb_s))
        or gl_eps < Decimal("0")
        or not isinstance(metrics.claims_f1_f5_on_4tu, bool)
        or not _is_nonbool_int(metrics.hostile_blind_false_alarms)
        or metrics.hostile_blind_false_alarms < 0
    ):
        return KillCriteriaReport(False, ("KILL_INVALID_METRICS",))
    rules = (
        (fpr > Decimal("0") or metrics.hostile_blind_false_alarms > 0, "KILL_KC1"),
        (abs(gl_delta) > gl_eps, "KILL_KC2"),
        (wip_s > Decimal("0.40") or ord_s > Decimal("0.50") or comp_s < Decimal("0.60"), "KILL_KC3_NO_N2"),
        (hours_saved <= Decimal("0") or metrics.claims_f1_f5_on_4tu, "KILL_KC4"),
        (verb_s > Decimal("0.50"), "KILL_KC5_VETO_INTENT"),
    )
    triggered = tuple(code for cond, code in rules if cond)
    return KillCriteriaReport(not triggered, triggered)
