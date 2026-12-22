"""Orchestration helper and CLI (`python -m erp_control_seam.white_label`) for white-label packs."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..adapters.level0.contract import Level0Options, Level0Sources, NormalizationReport
from ..adapters.level0.p2p_assertions import AssertionResult, run_p2p_assertions
from ..adapters.level0.quickbooks import QuickBooksReportNormalizer
from ..crypto import KeyPair, sha256_hex
from .materiality import CanaryGradeReport, MaterialityPartition, MaterialityPolicy, ReviewFinding, prioritize_findings
from .pdf_quarantine import ExtractedPdfText, PdfQuarantineBoundary, QuarantinedPdfBatch, write_canonical_bills_csv
from .tenant_vault import DealWorkspace, DeploymentJurisdiction, TenantVault, UseCaseKind
from .workpaper_exporter import (
    PartnerBrandProfile,
    WorkpaperIntegrityError,
    WorkpaperPackResult,
    export_white_label_workpaper_pack,
    sign_workpaper_manifest,
    verify_workpaper_pack,
)


@dataclass(frozen=True)
class WhiteLabelRunOutcome:
    deal: DealWorkspace
    pdf_batch: QuarantinedPdfBatch
    normalization: NormalizationReport
    p2p_results: dict[str, AssertionResult]
    partition: MaterialityPartition
    workpapers: WorkpaperPackResult


def _collect_csv_hashes(sources: Level0Sources, pdf_hashes: Mapping[str, str]) -> dict[str, str]:
    hashes = dict(pdf_hashes)
    for kind, path in sources.provided().items():
        hashes[f"{kind}:{path.name}"] = sha256_hex(path.read_bytes())
    return hashes


def run_white_label_deal(
    *,
    vault: TenantVault,
    firm_id: str,
    deal_id: str,
    api_key: str,
    brand: PartnerBrandProfile,
    use_case: UseCaseKind,
    deployment_mode: DeploymentJurisdiction,
    opened_at_utc: str,
    generated_at_utc: str,
    in_scope_from: str,
    date_format: str = "MDY",
    pdf_documents: Sequence[tuple[str, bytes]] = (),
    po_lines_path: Path | None = None,
    receipt_lines_path: Path | None = None,
    bill_lines_path: Path | None = None,
    adjustment_lines_path: Path | None = None,
    agreed_prices_path: Path | None = None,
    approval_steps_path: Path | None = None,
    column_overrides: Mapping[str, Mapping[str, str]] | None = None,
    home_currency: str | None = None,
    materiality_policy: MaterialityPolicy | None = None,
    pdf_extractor: Callable[[bytes, ExtractedPdfText], dict[str, Any]] | None = None,
    split_threshold_minor: Mapping[str, int] | None = None,
    agreed_price_tolerance_pct: Decimal | None = None,
    max_approval_latency_hours: Decimal | None = None,
    canary_report: CanaryGradeReport | None = None,
    override_review_queue: Sequence[ReviewFinding] | None = None,
    signer: KeyPair | None = None,
    signed_at_utc: str | None = None,
) -> WhiteLabelRunOutcome:
    """End-to-end isolated deal execution: vault -> PDF quarantine -> Level-0 P2P -> materiality -> white-label pack."""
    deal = vault.create_deal(
        firm_id,
        deal_id,
        api_key=api_key,
        use_case=use_case,
        deployment_mode=deployment_mode,
        opened_at_utc=opened_at_utc,
    )
    pdf_batch = PdfQuarantineBoundary(extractor=pdf_extractor, output_date_format=date_format).ingest_batch(
        pdf_documents
    )
    overrides: dict[str, dict[str, str]] = {k: dict(v) for k, v in (column_overrides or {}).items()}
    effective_bills = bill_lines_path
    if effective_bills is None and pdf_batch.canonical_bill_rows:
        effective_bills = write_canonical_bills_csv(
            pdf_batch.canonical_bill_rows, deal.quarantine_dir / "bills_from_pdf.csv"
        )
        overrides.setdefault("bill_lines", {}).setdefault("po_key", "PO")
    sources = Level0Sources(
        po_lines=po_lines_path,
        receipt_lines=receipt_lines_path,
        bill_lines=effective_bills,
        adjustment_lines=adjustment_lines_path,
        agreed_prices=agreed_prices_path,
        approval_steps=approval_steps_path,
    )
    options = Level0Options(
        date_format=date_format,
        vendor_column_holds="name",
        vendor_salt=deal.vendor_salt,
        person_column_holds="name",
        column_overrides=overrides,
        home_currency=home_currency,
    )
    conn = vault.open_deal_connection(firm_id, deal_id, api_key=api_key)
    try:
        normalization = QuickBooksReportNormalizer(options).normalize(sources, conn)
        p2p_results = run_p2p_assertions(
            conn,
            in_scope_from=in_scope_from,
            split_threshold_minor=split_threshold_minor,
            agreed_price_tolerance_pct=agreed_price_tolerance_pct,
            max_approval_latency_hours=max_approval_latency_hours,
        )
    finally:
        conn.close()
    partition = prioritize_findings(p2p_results, pdf_batch.review_queue, materiality_policy or MaterialityPolicy())
    input_hashes = _collect_csv_hashes(sources, pdf_batch.input_hashes)
    workpapers = export_white_label_workpaper_pack(
        deal=deal,
        brand=brand,
        p2p_results=p2p_results,
        partition=partition,
        input_file_hashes=input_hashes,
        canary_report=canary_report,
        generated_at_utc=generated_at_utc,
        override_review_queue=override_review_queue,
    )
    if signer is not None:
        sign_workpaper_manifest(workpapers.manifest_path, signer, signed_at_utc=signed_at_utc or generated_at_utc)
    return WhiteLabelRunOutcome(
        deal=deal,
        pdf_batch=pdf_batch,
        normalization=normalization,
        p2p_results=p2p_results,
        partition=partition,
        workpapers=workpapers,
    )


def _resolve_secret(secret_hex: str | None, secret_env: str | None) -> bytes | None:
    raw = secret_hex or (os.environ.get(secret_env) if secret_env else None)
    if not raw:
        return None
    try:
        return bytes.fromhex(raw.strip())
    except ValueError:
        return None


def _cmd_verify_pack(workpapers_dir: Path) -> int:
    try:
        verify_workpaper_pack(workpapers_dir)
    except WorkpaperIntegrityError as exc:
        print(json.dumps({"status": "FAILED", "code": exc.code, "detail": exc.detail}), file=sys.stderr)
        return 2
    print(json.dumps({"status": "OK", "workpapers_dir": str(workpapers_dir)}))
    return 0


def _cmd_verify_purge(cert_path: Path, vault_root: Path, master_secret: bytes | None) -> int:
    if master_secret is None:
        print(json.dumps({"status": "FAILED", "code": "SECRET_MISSING"}), file=sys.stderr)
        return 2
    vault = TenantVault(vault_root, master_secret)
    ok = vault.verify_purge_certificate(cert_path)
    print(json.dumps({"status": "OK" if ok else "FAILED", "cert_path": str(cert_path)}))
    return 0 if ok else 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="erp_control_seam.white_label")
    sub = parser.add_subparsers(dest="command", required=True)
    vp = sub.add_parser("verify-pack", help="Verify workpaper manifest and artifact SHA-256 digests.")
    vp.add_argument("workpapers_dir", type=Path)
    vg = sub.add_parser("verify-purge", help="Verify a deal purge certificate against the vault HMAC key.")
    vg.add_argument("cert_path", type=Path)
    vg.add_argument("--root", type=Path, required=True)
    vg.add_argument("--secret-hex", default=None)
    vg.add_argument("--secret-env", default="WL_VAULT_SECRET_HEX")
    args = parser.parse_args(argv)
    if args.command == "verify-pack":
        return _cmd_verify_pack(args.workpapers_dir)
    return _cmd_verify_purge(args.cert_path, args.root, _resolve_secret(args.secret_hex, args.secret_env))


if __name__ == "__main__":
    raise SystemExit(main())
