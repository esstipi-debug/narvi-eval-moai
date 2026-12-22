"""White-label partner workpaper exporter with Ed25519 attestation and tamper check.

Produces a re-executable, brand-isolated audit workpaper package inside a deal's
`workpapers/` directory:
  1. `<deal_id>.<brand.file_suffix>.xlsx` (Summary, ReviewQueue, PassiveAnnex, Lineage; no macros)
  2. `REVIEW_MEMO.md` (explicit NOT_EVALUABLE disclosures and partner checklist)
  3. `workpaper_manifest.json` (zero-float canonical JSON with SHA-256 artifact seals)

Enforces formula-injection neutralization on every cell and fails closed if any
internal brand identifier appears when `forbid_internal_brand_terms=True`.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table
from openpyxl.worksheet.worksheet import Worksheet

from ..adapters.level0.p2p_assertions import NOT_EVALUABLE, AssertionResult
from ..crypto import KeyPair, PublicKeyRegistry, canonical_hash, canonical_json_bytes, sha256_hex
from .materiality import CanaryGradeReport, MaterialityPartition, ReviewFinding
from .tenant_vault import DealWorkspace

DOMAIN_WL_WORKPAPER_ATTEST = "NARVI_WL_WORKPAPER_ATTEST_V1|"

_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{1,15}$")
_SUFFIX_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,23}$")
_HEX_COLOR_RE = re.compile(r"^[0-9A-Fa-f]{6}$")
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_INTERNAL_BRAND_TERMS = ("narvi", "kern")
_WRAP_THRESHOLD = 48


class WorkpaperBrandLeakError(Exception):
    """Raised fail-closed when an internal brand term appears in white-label deliverables."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"WORKPAPER_BRAND_LEAK: {detail}")
        self.code = "WORKPAPER_BRAND_LEAK"
        self.detail = detail


class WorkpaperIntegrityError(Exception):
    """Raised fail-closed when manifest hashes or structure fail verification."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class PartnerBrandProfile:
    firm_id: str
    firm_display_name: str
    sheet_prefix: str
    file_suffix: str
    accent_hex: str = "1E3A5F"
    confidentiality_footer: str = "CONFIDENTIAL — PREPARED FOR PARTNER SUPERVISORY REVIEW"
    jurisdiction_notice: str = (
        "Non-attest analytical workpapers; partner firm retains supervisory review and sign-off."
    )
    forbid_internal_brand_terms: bool = True

    def __post_init__(self) -> None:
        if not self.firm_display_name or not self.firm_display_name.strip():
            raise ValueError("firm_display_name must be non-empty.")
        if not _PREFIX_RE.fullmatch(self.sheet_prefix):
            raise ValueError(f"sheet_prefix={self.sheet_prefix!r} must match ^[A-Za-z][A-Za-z0-9_]{{1,15}}$.")
        if not _SUFFIX_RE.fullmatch(self.file_suffix):
            raise ValueError(f"file_suffix={self.file_suffix!r} must match ^[a-z0-9][a-z0-9_-]{{1,23}}$.")
        if not _HEX_COLOR_RE.fullmatch(self.accent_hex):
            raise ValueError(f"accent_hex={self.accent_hex!r} must be a 6-digit hex RGB string.")

    @property
    def sheet_names(self) -> tuple[str, str, str, str]:
        return (
            f"{self.sheet_prefix}_Summary",
            f"{self.sheet_prefix}_ReviewQueue",
            f"{self.sheet_prefix}_PassiveAnnex",
            f"{self.sheet_prefix}_Lineage",
        )


@dataclass(frozen=True)
class WorkpaperPackResult:
    workbook_path: Path
    memo_path: Path
    manifest_path: Path
    pack_hash: str
    artifact_hashes: dict[str, str]


def _defuse_cell(value: object) -> object:
    if value is None or isinstance(value, (int, bool)):
        return value
    text = str(value)
    if text.startswith(_FORMULA_START) or text.lstrip().startswith(("=", "+", "-", "@")):
        return f"'{text}"
    return text


def _sin_floats(obj: Any, path: str = "$") -> None:
    if isinstance(obj, float):
        raise WorkpaperIntegrityError("FLOAT_FORBIDDEN_IN_MANIFEST", f"Float at {path} is forbidden: {obj!r}.")
    if isinstance(obj, Mapping):
        for key, value in obj.items():
            _sin_floats(value, f"{path}.{key}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _sin_floats(item, f"{path}[{idx}]")


def _atomic_write_bytes(dest: Path, data: bytes, *, suffix: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".wl-", suffix=suffix)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _atomic_save_workbook(wb: Workbook, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".wl-", suffix=".xlsx")
    os.close(fd)
    try:
        wb.save(tmp_name)
        os.replace(tmp_name, dest)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _style_sheet(ws: Worksheet, widths: Sequence[int], accent_hex: str, *, header_row: int = 1) -> None:
    head_fill = PatternFill("solid", fgColor=accent_hex.upper())
    head_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Calibri", size=10, color="111827")
    border = Border(bottom=Side(style="thin", color="D1D5DB"))
    for row in ws.iter_rows(min_row=1, max_row=ws.max_row, max_col=ws.max_column):
        is_head = row[0].row == header_row
        for cell in row:
            wide = cell.column <= len(widths) and widths[cell.column - 1] >= _WRAP_THRESHOLD
            if is_head:
                cell.fill = head_fill
                cell.font = head_font
            else:
                cell.font = body_font
            cell.border = border
            cell.alignment = Alignment(vertical="top", wrap_text=wide and not is_head)
    for idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    ws.sheet_properties.tabColor = accent_hex.upper()
    ws.freeze_panes = f"A{header_row + 1}"


def _write_summary_sheet(
    ws: Worksheet,
    *,
    deal: DealWorkspace,
    brand: PartnerBrandProfile,
    p2p_results: Mapping[str, AssertionResult],
    partition: MaterialityPartition,
    queue_items: Sequence[ReviewFinding],
    canary_report: CanaryGradeReport | None,
    generated_at_utc: str,
) -> None:
    ws.append(["Field", "Value"])
    meta_rows = [
        ("Partner Firm", _defuse_cell(brand.firm_display_name)),
        ("Deal Reference", _defuse_cell(deal.deal_id)),
        ("Use Case", deal.use_case.value),
        ("Deployment Mode", deal.deployment_mode.value),
        ("Generated UTC", generated_at_utc),
        ("Total Input Findings", partition.total_input_findings),
        ("Escalated Review Queue", len(queue_items)),
        ("Passive Annex Items", len(partition.passive_annex)),
        ("Jurisdiction Notice", _defuse_cell(brand.jurisdiction_notice)),
        ("Confidentiality", _defuse_cell(brand.confidentiality_footer)),
    ]
    if canary_report is not None:
        meta_rows.extend(
            [
                ("Canary Catch Rate (bps)", canary_report.catch_rate_bps),
                ("Canary Gate Passed", str(canary_report.passed)),
                ("Rubber-Stamp Alert", str(canary_report.rubber_stamp_alert)),
            ]
        )
    for key, val in meta_rows:
        ws.append([key, val])
    ws.append([])
    assertion_header_row = ws.max_row + 1
    ws.append(["Rule ID", "Status", "Evaluated Rows", "Findings Count", "Reason"])
    for rule_id in sorted(p2p_results):
        res = p2p_results[rule_id]
        ws.append(
            [
                rule_id,
                res.status,
                res.evaluated if res.evaluated is not None else 0,
                len(res.rows),
                _defuse_cell(res.reason or ""),
            ]
        )
    _style_sheet(ws, (28, 42, 18, 18, 36), brand.accent_hex, header_row=1)
    head_fill = PatternFill("solid", fgColor=brand.accent_hex.upper())
    head_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    for cell in ws[assertion_header_row]:
        cell.fill = head_fill
        cell.font = head_font


def _write_findings_sheet(
    ws: Worksheet,
    findings: Sequence[ReviewFinding],
    *,
    brand: PartnerBrandProfile,
    include_signoff_cols: bool,
) -> None:
    headers = [
        "finding_id",
        "source_kind",
        "rule_id",
        "reason_code",
        "reference",
        "currency",
        "exposure_minor",
        "source_citation",
        "detail",
    ]
    if include_signoff_cols:
        headers.extend(["reviewer_id", "disposition", "review_notes", "signed_at_utc"])
    ws.append(headers)
    for item in findings:
        row: list[object] = [
            _defuse_cell(item.finding_id),
            _defuse_cell(item.source_kind),
            _defuse_cell(item.rule_id),
            _defuse_cell(item.reason_code),
            _defuse_cell(item.reference),
            _defuse_cell(item.currency or ""),
            item.exposure_minor,
            _defuse_cell(item.source_citation),
            _defuse_cell(item.detail),
        ]
        if include_signoff_cols:
            row.extend(["", "", "", ""])
        ws.append(row)
    widths = (16, 16, 28, 26, 26, 10, 16, 36, 56, 18, 14, 34, 22)[: len(headers)]
    _style_sheet(ws, widths, brand.accent_hex, header_row=1)


def _write_lineage_sheet(
    ws: Worksheet,
    *,
    deal: DealWorkspace,
    brand: PartnerBrandProfile,
    partition: MaterialityPartition,
    input_file_hashes: Mapping[str, str],
    generated_at_utc: str,
) -> None:
    ws.append(["Artifact", "SHA-256", "Scope / Policy Anchor"])
    for name in sorted(input_file_hashes):
        ws.append([_defuse_cell(name), input_file_hashes[name], deal.deal_id])
    ws.append(["materiality_policy", partition.policy_hash, f"generated_at={generated_at_utc}"])
    last_row = max(2, ws.max_row)
    ws.add_table(Table(displayName=f"{brand.sheet_prefix}Lineage", ref=f"A1:C{last_row}"))
    _style_sheet(ws, (36, 68, 32), brand.accent_hex, header_row=1)


def _build_memo_markdown(
    *,
    deal: DealWorkspace,
    brand: PartnerBrandProfile,
    p2p_results: Mapping[str, AssertionResult],
    partition: MaterialityPartition,
    queue_items: Sequence[ReviewFinding],
    canary_report: CanaryGradeReport | None,
    generated_at_utc: str,
) -> str:
    not_eval = [
        f"- `{name}` (`{res.reason or 'MISSING_SOURCE'}`)"
        for name, res in sorted(p2p_results.items())
        if res.status == NOT_EVALUABLE
    ]
    top_items = [
        (
            f"- **{item.finding_id}** | `{item.rule_id}` / `{item.reason_code}` "
            f"| ref `{item.reference}` | exposure_minor={item.exposure_minor} "
            f"{item.currency or ''} | `{item.source_citation}`"
        )
        for item in queue_items[:10]
    ]
    partition_summary = (
        f"`{len(queue_items)}` escalated / `{len(partition.passive_annex)}` passive "
        f"(`{partition.total_input_findings}` input findings)"
    )
    lines = [
        f"# {brand.firm_display_name} — Supervisory Review Memo",
        "",
        f"- **Deal ID:** `{deal.deal_id}`",
        f"- **Use Case:** `{deal.use_case.value}`",
        f"- **Deployment Mode:** `{deal.deployment_mode.value}`",
        f"- **Generated UTC:** `{generated_at_utc}`",
        f"- **Materiality Partition:** {partition_summary}",
        "",
        f"> {brand.jurisdiction_notice}",
        "",
        "## Scope Boundaries (`NOT_EVALUABLE`)",
        *(not_eval or ["- All evaluated rules had required source exports present."]),
        "",
        "## Prioritized Review Queue",
        *(top_items or ["- No escalated findings in queue."]),
    ]
    if canary_report is not None:
        canary_line = (
            f"- Canaries caught: `{canary_report.caught_canaries}/{canary_report.total_canaries}` "
            f"(`{canary_report.catch_rate_bps}` bps; gate=`{canary_report.min_catch_rate_bps}` bps)"
        )
        lines.extend(
            [
                "",
                "## Blind Quality Calibration",
                canary_line,
                f"- Rubber-stamp alert: `{canary_report.rubber_stamp_alert}`",
            ]
        )
    lines.extend(["", "---", f"*{brand.confidentiality_footer}*"])
    return "\n".join(lines) + "\n"


def _assert_no_brand_leak(brand: PartnerBrandProfile, wb: Workbook, memo_text: str) -> None:
    if not brand.forbid_internal_brand_terms:
        return
    display_lower = brand.firm_display_name.casefold()
    blocked = tuple(term for term in _INTERNAL_BRAND_TERMS if term not in display_lower)
    if not blocked:
        return
    for sheet_name in wb.sheetnames:
        _check_text_clean(sheet_name, f"sheet name {sheet_name!r}", blocked)
        ws = wb[sheet_name]
        for table_name in ws.tables:
            _check_text_clean(table_name, f"table name {table_name!r}", blocked)
        for row in ws.iter_rows(values_only=True):
            for val in row:
                if val is not None:
                    _check_text_clean(str(val), f"cell in {sheet_name}", blocked)
    _check_text_clean(memo_text, "REVIEW_MEMO.md", blocked)


def _check_text_clean(text: str, location: str, blocked: tuple[str, ...]) -> None:
    lowered = text.casefold()
    for term in blocked:
        if term in lowered:
            raise WorkpaperBrandLeakError(f"Internal brand term {term!r} found in {location}.")


def export_white_label_workpaper_pack(
    *,
    deal: DealWorkspace,
    brand: PartnerBrandProfile,
    p2p_results: Mapping[str, AssertionResult],
    partition: MaterialityPartition,
    input_file_hashes: Mapping[str, str],
    canary_report: CanaryGradeReport | None = None,
    generated_at_utc: str,
    override_review_queue: Sequence[ReviewFinding] | None = None,
) -> WorkpaperPackResult:
    """Render `.xlsx`, `REVIEW_MEMO.md`, and canonical `workpaper_manifest.json` under partner branding."""
    queue_items = tuple(override_review_queue) if override_review_queue is not None else partition.escalated_queue
    wb = Workbook()
    ws_summary = wb.active
    s_name, q_name, p_name, l_name = brand.sheet_names
    ws_summary.title = s_name
    ws_queue = wb.create_sheet(q_name)
    ws_passive = wb.create_sheet(p_name)
    ws_lineage = wb.create_sheet(l_name)
    _write_summary_sheet(
        ws_summary,
        deal=deal,
        brand=brand,
        p2p_results=p2p_results,
        partition=partition,
        queue_items=queue_items,
        canary_report=canary_report,
        generated_at_utc=generated_at_utc,
    )
    _write_findings_sheet(ws_queue, queue_items, brand=brand, include_signoff_cols=True)
    _write_findings_sheet(ws_passive, partition.passive_annex, brand=brand, include_signoff_cols=False)
    _write_lineage_sheet(
        ws_lineage,
        deal=deal,
        brand=brand,
        partition=partition,
        input_file_hashes=input_file_hashes,
        generated_at_utc=generated_at_utc,
    )
    memo_text = _build_memo_markdown(
        deal=deal,
        brand=brand,
        p2p_results=p2p_results,
        partition=partition,
        queue_items=queue_items,
        canary_report=canary_report,
        generated_at_utc=generated_at_utc,
    )
    _assert_no_brand_leak(brand, wb, memo_text)
    workbook_path = deal.workpapers_dir / f"{deal.deal_id}.{brand.file_suffix}.xlsx"
    memo_path = deal.workpapers_dir / "REVIEW_MEMO.md"
    manifest_path = deal.workpapers_dir / "workpaper_manifest.json"
    _atomic_save_workbook(wb, workbook_path)
    _atomic_write_bytes(memo_path, memo_text.encode("utf-8"), suffix=".md")
    artifact_hashes = {
        workbook_path.name: sha256_hex(workbook_path.read_bytes()),
        memo_path.name: sha256_hex(memo_path.read_bytes()),
    }
    manifest_body = _build_manifest_body(
        deal=deal,
        brand=brand,
        p2p_results=p2p_results,
        partition=partition,
        queue_items=queue_items,
        input_file_hashes=input_file_hashes,
        artifact_hashes=artifact_hashes,
        canary_report=canary_report,
        generated_at_utc=generated_at_utc,
    )
    _sin_floats(manifest_body)
    pack_hash = canonical_hash(manifest_body)
    manifest = {**manifest_body, "pack_hash": pack_hash}
    _atomic_write_bytes(manifest_path, canonical_json_bytes(manifest) + b"\n", suffix=".json")
    return WorkpaperPackResult(
        workbook_path=workbook_path,
        memo_path=memo_path,
        manifest_path=manifest_path,
        pack_hash=pack_hash,
        artifact_hashes=artifact_hashes,
    )


def _build_manifest_body(
    *,
    deal: DealWorkspace,
    brand: PartnerBrandProfile,
    p2p_results: Mapping[str, AssertionResult],
    partition: MaterialityPartition,
    queue_items: Sequence[ReviewFinding],
    input_file_hashes: Mapping[str, str],
    artifact_hashes: Mapping[str, str],
    canary_report: CanaryGradeReport | None,
    generated_at_utc: str,
) -> dict[str, Any]:
    return {
        "schema_version": "wl.workpaper.v1",
        "firm_id": deal.firm_id,
        "deal_id": deal.deal_id,
        "brand_display_name": brand.firm_display_name,
        "use_case": deal.use_case.value,
        "deployment_mode": deal.deployment_mode.value,
        "generated_at_utc": generated_at_utc,
        "policy_hash": partition.policy_hash,
        "counts": {
            "total_input_findings": partition.total_input_findings,
            "escalated_queue": len(queue_items),
            "passive_annex": len(partition.passive_annex),
        },
        "canary_summary": (
            None
            if canary_report is None
            else {
                "total_canaries": canary_report.total_canaries,
                "caught_canaries": canary_report.caught_canaries,
                "catch_rate_bps": canary_report.catch_rate_bps,
                "min_catch_rate_bps": canary_report.min_catch_rate_bps,
                "passed": canary_report.passed,
                "rubber_stamp_alert": canary_report.rubber_stamp_alert,
            }
        ),
        "assertions": {
            rule_id: {
                "status": res.status,
                "evaluated": res.evaluated,
                "findings_count": len(res.rows),
                "reason": res.reason,
            }
            for rule_id, res in sorted(p2p_results.items())
        },
        "input_hashes": {k: input_file_hashes[k] for k in sorted(input_file_hashes)},
        "artifacts": {k: artifact_hashes[k] for k in sorted(artifact_hashes)},
    }


def _load_manifest_dict(manifest_path: Path) -> dict[str, Any]:
    if not manifest_path.is_file():
        raise WorkpaperIntegrityError("MANIFEST_MISSING", f"{manifest_path} does not exist.")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkpaperIntegrityError("MANIFEST_CORRUPT", f"Cannot parse manifest: {exc}") from exc
    if not isinstance(raw, dict):
        raise WorkpaperIntegrityError("MANIFEST_CORRUPT", "Manifest root must be an object.")
    _sin_floats(raw)
    return raw


def verify_workpaper_pack(workpapers_dir: Path) -> bool:
    """Recompute every artifact SHA-256 and canonical `pack_hash`; fail closed on any tamper."""
    wp_dir = Path(workpapers_dir)
    raw = _load_manifest_dict(wp_dir / "workpaper_manifest.json")
    pack_hash = raw.get("pack_hash")
    artifacts = raw.get("artifacts")
    if not isinstance(pack_hash, str) or not isinstance(artifacts, dict) or not artifacts:
        raise WorkpaperIntegrityError("MANIFEST_CORRUPT", "Manifest missing pack_hash or artifacts map.")
    body = {k: v for k, v in raw.items() if k not in ("pack_hash", "attestation")}
    expected_pack_hash = canonical_hash(body)
    if not hmac.compare_digest(expected_pack_hash, pack_hash):
        raise WorkpaperIntegrityError("PACK_HASH_MISMATCH", "workpaper_manifest.json pack_hash mismatch.")
    for filename, expected_sha in artifacts.items():
        if Path(filename).name != filename:
            raise WorkpaperIntegrityError("ARTIFACT_PATH_INVALID", f"Invalid artifact path: {filename!r}.")
        target = wp_dir / filename
        if not target.is_file():
            raise WorkpaperIntegrityError("ARTIFACT_MISSING", f"Missing artifact: {filename}.")
        actual_sha = sha256_hex(target.read_bytes())
        if not isinstance(expected_sha, str) or not hmac.compare_digest(actual_sha, expected_sha):
            raise WorkpaperIntegrityError("ARTIFACT_HASH_MISMATCH", f"Tamper detected in {filename}.")
    return True


def sign_workpaper_manifest(manifest_path: Path, signer: KeyPair, *, signed_at_utc: str) -> dict[str, Any]:
    """Attach an Ed25519 signature over `pack_hash` after verifying pack integrity."""
    m_path = Path(manifest_path)
    verify_workpaper_pack(m_path.parent)
    manifest = _load_manifest_dict(m_path)
    attest_body = {
        "firm_id": manifest["firm_id"],
        "deal_id": manifest["deal_id"],
        "pack_hash": manifest["pack_hash"],
        "signed_at_utc": signed_at_utc,
    }
    signature = signer.sign(DOMAIN_WL_WORKPAPER_ATTEST, attest_body)
    updated = {
        **manifest,
        "attestation": {
            "signer_id": signer.principal_id,
            "signed_at_utc": signed_at_utc,
            "signature_ed25519": signature,
        },
    }
    _atomic_write_bytes(m_path, canonical_json_bytes(updated) + b"\n", suffix=".json")
    return updated


def verify_workpaper_manifest(manifest_path: Path, registry: PublicKeyRegistry) -> bool:
    """Verify pack integrity AND Ed25519 partner signature fail-closed."""
    m_path = Path(manifest_path)
    try:
        verify_workpaper_pack(m_path.parent)
        manifest = _load_manifest_dict(m_path)
    except WorkpaperIntegrityError:
        return False
    attestation = manifest.get("attestation")
    if not isinstance(attestation, dict):
        return False
    signer_id = attestation.get("signer_id")
    signed_at = attestation.get("signed_at_utc")
    signature = attestation.get("signature_ed25519")
    if not all(isinstance(x, str) and x for x in (signer_id, signed_at, signature)):
        return False
    attest_body = {
        "firm_id": manifest["firm_id"],
        "deal_id": manifest["deal_id"],
        "pack_hash": manifest["pack_hash"],
        "signed_at_utc": signed_at,
    }
    return registry.verify_principal(signer_id, DOMAIN_WL_WORKPAPER_ATTEST, attest_body, signature)
