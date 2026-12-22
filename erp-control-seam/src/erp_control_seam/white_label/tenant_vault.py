"""Isolated multi-firm / per-deal ephemeral workspaces and jurisdiction guardrails.

Enforces three non-negotiable white-label operational boundaries:
  1. Path-safe firm/deal isolation: every partner firm and deal lives in its own
     directory with its own SQLite canonical database and per-deal anonymization salt.
  2. Revocable per-firm API keys: stored exclusively as domain-separated HMAC-SHA256
     digests (`DOMAIN_WL_API_KEY`); plaintext keys never touch disk.
  3. Jurisdiction guardrail & verifiable purge: remote customs-filing preparation is
     blocked fail-closed (`JURISDICTION_BLOCKED`), and closing a deal zero-fills and
     removes all deal files before issuing a signed `PurgeCertificate`.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from ..adapters.level0.canonical import open_canonical
from ..crypto import (
    MIN_HMAC_KEY_BYTES,
    CryptoError,
    KeyPair,
    PublicKeyRegistry,
    canonical_hash,
    canonical_json_bytes,
    compute_domain_hmac,
    sha256_hex,
)

DOMAIN_WL_API_KEY = "NARVI_WL_API_KEY_V1|"
DOMAIN_WL_PURGE_CERT = "NARVI_WL_PURGE_CERT_V1|"

_VALID_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_HEX_KEY_ID_RE = re.compile(r"^[a-f0-9]{12}$")
_HEX_SECRET_RE = re.compile(r"^[a-f0-9]{48}$")
_WINDOWS_RESERVED = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_WIPE_CHUNK_BYTES = 65_536


class TenantVaultError(Exception):
    """Fail-closed tenant isolation, jurisdiction, or purge error."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class DeploymentJurisdiction(str, Enum):
    REMOTE_NON_ATTEST_FDD = "REMOTE_NON_ATTEST_FDD"
    REMOTE_COMMERCIAL_FREIGHT = "REMOTE_COMMERCIAL_FREIGHT"
    US_SELF_HOSTED_CUSTOMS = "US_SELF_HOSTED_CUSTOMS"


class UseCaseKind(str, Enum):
    FINANCIAL_WORKING_CAPITAL_DD = "FINANCIAL_WORKING_CAPITAL_DD"
    COMMERCIAL_FREIGHT_AUDIT = "COMMERCIAL_FREIGHT_AUDIT"
    CUSTOMS_FILING_PREP = "CUSTOMS_FILING_PREP"


def _validate_id(value: str, label: str) -> str:
    if not isinstance(value, str):
        raise TenantVaultError("INVALID_TENANT_ID", f"{label} must be a string.")
    cleaned = value.strip()
    if not _VALID_ID_RE.fullmatch(cleaned) or cleaned in _WINDOWS_RESERVED:
        raise TenantVaultError(
            "INVALID_TENANT_ID",
            f"{label}={value!r} must match ^[a-z0-9][a-z0-9_-]{{1,47}}$ and not be a reserved name.",
        )
    return cleaned


def assert_jurisdiction_allowed(use_case: UseCaseKind, deployment_mode: DeploymentJurisdiction) -> None:
    """Block offshore/remote preparation of US customs-filing data under 19 CFR Part 111."""
    if use_case == UseCaseKind.CUSTOMS_FILING_PREP and deployment_mode != DeploymentJurisdiction.US_SELF_HOSTED_CUSTOMS:
        raise TenantVaultError(
            "JURISDICTION_BLOCKED",
            "CUSTOMS_FILING_PREP cannot run remotely; deploy as US_SELF_HOSTED_CUSTOMS inside the US partner cloud.",
        )


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = canonical_json_bytes(payload) + b"\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".wl-", suffix=".json")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def _require_master_secret(master_secret: bytes) -> bytes:
    if not isinstance(master_secret, (bytes, bytearray)) or len(master_secret) < MIN_HMAC_KEY_BYTES:
        raise CryptoError(f"FAIL_CLOSED: master_secret must be >= {MIN_HMAC_KEY_BYTES} bytes.")
    return bytes(master_secret)


def _parse_api_key(api_key: str) -> tuple[str, str, str] | None:
    if not isinstance(api_key, str) or not api_key.startswith("wl_"):
        return None
    parts = api_key[3:].rsplit("_", 2)
    if len(parts) != 3:
        return None
    firm_id, key_id, raw_secret = parts
    if not _VALID_ID_RE.fullmatch(firm_id) or firm_id in _WINDOWS_RESERVED:
        return None
    if not _HEX_KEY_ID_RE.fullmatch(key_id) or not _HEX_SECRET_RE.fullmatch(raw_secret):
        return None
    return firm_id, key_id, raw_secret


@dataclass(frozen=True)
class IssuedFirmKey:
    firm_id: str
    key_id: str
    api_key: str
    issued_at_utc: str


class FirmKeyRegistry:
    """Stores revocable per-firm key metadata and domain-separated HMAC digests."""

    def __init__(self, registry_path: Path, master_secret: bytes) -> None:
        self._path = Path(registry_path)
        self._master_secret = _require_master_secret(master_secret)

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self._path.is_file():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TenantVaultError("KEY_REGISTRY_CORRUPT", f"Cannot read firm key registry: {exc}") from exc
        if not isinstance(raw, dict):
            raise TenantVaultError("KEY_REGISTRY_CORRUPT", "Firm key registry root must be an object.")
        return raw

    def issue_key(self, firm_id: str, *, issued_at_utc: str) -> IssuedFirmKey:
        clean_firm = _validate_id(firm_id, "firm_id")
        if not isinstance(issued_at_utc, str) or not issued_at_utc.strip():
            raise TenantVaultError("INVALID_TIMESTAMP", "issued_at_utc must be non-empty.")
        entries = self._load()
        key_id = secrets.token_hex(6)
        raw_secret = secrets.token_hex(24)
        key_hmac = compute_domain_hmac(
            self._master_secret,
            DOMAIN_WL_API_KEY,
            {"firm_id": clean_firm, "key_id": key_id, "secret_hex": raw_secret},
        )
        entries[key_id] = {
            "firm_id": clean_firm,
            "key_hmac": key_hmac,
            "issued_at_utc": issued_at_utc.strip(),
            "revoked_at_utc": None,
        }
        _atomic_write_json(self._path, entries)
        return IssuedFirmKey(
            firm_id=clean_firm,
            key_id=key_id,
            api_key=f"wl_{clean_firm}_{key_id}_{raw_secret}",
            issued_at_utc=issued_at_utc.strip(),
        )

    def verify_key(self, firm_id: str, api_key: str) -> str:
        clean_firm = _validate_id(firm_id, "firm_id")
        parsed = _parse_api_key(api_key)
        if parsed is None:
            raise TenantVaultError("FIRM_ACCESS_DENIED", "Malformed firm API key.")
        key_firm, key_id, raw_secret = parsed
        if not hmac.compare_digest(key_firm, clean_firm):
            raise TenantVaultError("FIRM_ACCESS_DENIED", "API key does not belong to target firm.")
        entries = self._load()
        entry = entries.get(key_id)
        if not isinstance(entry, dict) or entry.get("firm_id") != clean_firm:
            raise TenantVaultError("FIRM_ACCESS_DENIED", "Unknown API key for firm.")
        if entry.get("revoked_at_utc") is not None:
            raise TenantVaultError("FIRM_ACCESS_DENIED", f"API key {key_id} has been revoked.")
        expected = compute_domain_hmac(
            self._master_secret,
            DOMAIN_WL_API_KEY,
            {"firm_id": clean_firm, "key_id": key_id, "secret_hex": raw_secret},
        )
        stored_hmac = entry.get("key_hmac")
        if not isinstance(stored_hmac, str) or not hmac.compare_digest(expected, stored_hmac):
            raise TenantVaultError("FIRM_ACCESS_DENIED", "API key verification failed.")
        return key_id

    def revoke_key(self, firm_id: str, key_id: str, *, revoked_at_utc: str) -> None:
        clean_firm = _validate_id(firm_id, "firm_id")
        if not isinstance(revoked_at_utc, str) or not revoked_at_utc.strip():
            raise TenantVaultError("INVALID_TIMESTAMP", "revoked_at_utc must be non-empty.")
        entries = self._load()
        entry = entries.get(key_id)
        if not isinstance(entry, dict) or entry.get("firm_id") != clean_firm:
            raise TenantVaultError("FIRM_ACCESS_DENIED", f"Unknown key_id={key_id!r} for firm {clean_firm!r}.")
        entry["revoked_at_utc"] = revoked_at_utc.strip()
        _atomic_write_json(self._path, entries)


@dataclass(frozen=True)
class DealWorkspace:
    firm_id: str
    deal_id: str
    deal_dir: Path
    canonical_db_path: Path
    quarantine_dir: Path
    workpapers_dir: Path
    vendor_salt_hex: str
    use_case: UseCaseKind
    deployment_mode: DeploymentJurisdiction
    opened_at_utc: str

    @property
    def vendor_salt(self) -> bytes:
        return bytes.fromhex(self.vendor_salt_hex)


@dataclass(frozen=True)
class PurgeCertificate:
    firm_id: str
    deal_id: str
    purged_at_utc: str
    wiped_files_sha256: dict[str, str]
    certificate_hash: str
    hmac_hex: str
    ed25519_signer_id: str | None = None
    ed25519_signature: str | None = None


def _zero_wipe_file(path: Path) -> None:
    size = path.stat().st_size
    if size > 0:
        zeros = b"\x00" * min(size, _WIPE_CHUNK_BYTES)
        remaining = size
        with path.open("r+b") as handle:
            while remaining > 0:
                chunk = zeros if remaining >= len(zeros) else b"\x00" * remaining
                handle.write(chunk)
                remaining -= len(chunk)
            handle.flush()
            os.fsync(handle.fileno())
    path.unlink()


def _has_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, dict):
        return any(_has_float(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_float(v) for v in obj)
    return False


class TenantVault:
    """Manages isolated per-firm, per-deal directories, SQLite DBs, and verifiable purges."""

    def __init__(self, root: Path, master_secret: bytes) -> None:
        self.root = Path(root)
        self._master_secret = _require_master_secret(master_secret)
        self.registry = FirmKeyRegistry(self.root / "_registry" / "firm_keys.json", self._master_secret)

    def _deal_dir(self, firm_id: str, deal_id: str) -> tuple[str, str, Path]:
        clean_firm = _validate_id(firm_id, "firm_id")
        clean_deal = _validate_id(deal_id, "deal_id")
        deal_dir = (self.root / clean_firm / clean_deal).resolve()
        expected_parent = (self.root / clean_firm).resolve()
        if deal_dir.parent != expected_parent:
            raise TenantVaultError("INVALID_TENANT_ID", "Resolved deal directory escaped tenant boundary.")
        return clean_firm, clean_deal, deal_dir

    def create_deal(
        self,
        firm_id: str,
        deal_id: str,
        *,
        api_key: str,
        use_case: UseCaseKind,
        deployment_mode: DeploymentJurisdiction,
        opened_at_utc: str,
    ) -> DealWorkspace:
        clean_firm, clean_deal, deal_dir = self._deal_dir(firm_id, deal_id)
        self.registry.verify_key(clean_firm, api_key)
        assert_jurisdiction_allowed(use_case, deployment_mode)
        if deal_dir.exists():
            raise TenantVaultError("DEAL_ALREADY_EXISTS", f"Deal {clean_firm}/{clean_deal} already exists.")
        quarantine_dir = deal_dir / "quarantine"
        workpapers_dir = deal_dir / "workpapers"
        quarantine_dir.mkdir(parents=True, exist_ok=False)
        workpapers_dir.mkdir(parents=True, exist_ok=False)
        canonical_db_path = deal_dir / "canonical.sqlite3"
        conn = open_canonical(canonical_db_path)
        conn.close()
        vendor_salt_hex = secrets.token_bytes(32).hex()
        meta = {
            "firm_id": clean_firm,
            "deal_id": clean_deal,
            "vendor_salt_hex": vendor_salt_hex,
            "use_case": use_case.value,
            "deployment_mode": deployment_mode.value,
            "opened_at_utc": opened_at_utc,
        }
        _atomic_write_json(deal_dir / "deal_meta.json", meta)
        return DealWorkspace(
            firm_id=clean_firm,
            deal_id=clean_deal,
            deal_dir=deal_dir,
            canonical_db_path=canonical_db_path,
            quarantine_dir=quarantine_dir,
            workpapers_dir=workpapers_dir,
            vendor_salt_hex=vendor_salt_hex,
            use_case=use_case,
            deployment_mode=deployment_mode,
            opened_at_utc=opened_at_utc,
        )

    def load_deal(self, firm_id: str, deal_id: str, *, api_key: str) -> DealWorkspace:
        clean_firm, clean_deal, deal_dir = self._deal_dir(firm_id, deal_id)
        self.registry.verify_key(clean_firm, api_key)
        meta_path = deal_dir / "deal_meta.json"
        if not meta_path.is_file():
            raise TenantVaultError("DEAL_NOT_FOUND", f"Deal {clean_firm}/{clean_deal} does not exist.")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("firm_id") != clean_firm or meta.get("deal_id") != clean_deal:
            raise TenantVaultError("DEAL_SCOPE_MISMATCH", "Deal metadata scope does not match requested firm/deal.")
        return DealWorkspace(
            firm_id=clean_firm,
            deal_id=clean_deal,
            deal_dir=deal_dir,
            canonical_db_path=deal_dir / "canonical.sqlite3",
            quarantine_dir=deal_dir / "quarantine",
            workpapers_dir=deal_dir / "workpapers",
            vendor_salt_hex=str(meta["vendor_salt_hex"]),
            use_case=UseCaseKind(meta["use_case"]),
            deployment_mode=DeploymentJurisdiction(meta["deployment_mode"]),
            opened_at_utc=str(meta["opened_at_utc"]),
        )

    def open_deal_connection(self, firm_id: str, deal_id: str, *, api_key: str) -> sqlite3.Connection:
        deal = self.load_deal(firm_id, deal_id, api_key=api_key)
        if not deal.canonical_db_path.is_file():
            raise TenantVaultError("DEAL_NOT_FOUND", f"Missing canonical DB for {deal.firm_id}/{deal.deal_id}.")
        return open_canonical(deal.canonical_db_path)

    def purge_deal(
        self,
        firm_id: str,
        deal_id: str,
        *,
        api_key: str,
        purged_at_utc: str,
        signer: KeyPair | None = None,
    ) -> PurgeCertificate:
        deal = self.load_deal(firm_id, deal_id, api_key=api_key)
        files = sorted(
            (p for p in deal.deal_dir.rglob("*") if p.is_file()),
            key=lambda p: p.relative_to(deal.deal_dir).as_posix(),
        )
        wiped_hashes: dict[str, str] = {}
        for file_path in files:
            rel = file_path.relative_to(deal.deal_dir).as_posix()
            wiped_hashes[rel] = sha256_hex(file_path.read_bytes())
        for file_path in files:
            _zero_wipe_file(file_path)
        shutil.rmtree(deal.deal_dir)
        if deal.deal_dir.exists():
            raise TenantVaultError("PURGE_INCOMPLETE", f"Deal directory {deal.deal_dir} survived purge.")
        body = {
            "firm_id": deal.firm_id,
            "deal_id": deal.deal_id,
            "purged_at_utc": purged_at_utc,
            "wiped_files_sha256": wiped_hashes,
        }
        certificate_hash = canonical_hash(body)
        hmac_payload = {**body, "certificate_hash": certificate_hash}
        hmac_hex = compute_domain_hmac(self._master_secret, DOMAIN_WL_PURGE_CERT, hmac_payload)
        signer_id = signer.principal_id if signer is not None else None
        ed25519_sig = signer.sign(DOMAIN_WL_PURGE_CERT, hmac_payload) if signer is not None else None
        cert_payload = {
            **hmac_payload,
            "hmac_hex": hmac_hex,
            "ed25519_signer_id": signer_id,
            "ed25519_signature": ed25519_sig,
        }
        receipt_path = self.root / "_purge_receipts" / f"{deal.firm_id}__{deal.deal_id}.json"
        _atomic_write_json(receipt_path, cert_payload)
        return PurgeCertificate(
            firm_id=deal.firm_id,
            deal_id=deal.deal_id,
            purged_at_utc=purged_at_utc,
            wiped_files_sha256=wiped_hashes,
            certificate_hash=certificate_hash,
            hmac_hex=hmac_hex,
            ed25519_signer_id=signer_id,
            ed25519_signature=ed25519_sig,
        )

    def verify_purge_certificate(
        self, cert_path: Path, *, signer_registry: PublicKeyRegistry | None = None
    ) -> bool:
        try:
            raw = json.loads(Path(cert_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(raw, dict) or _has_float(raw):
            return False
        required = ("firm_id", "deal_id", "purged_at_utc", "wiped_files_sha256", "certificate_hash", "hmac_hex")
        if any(key not in raw for key in required) or not isinstance(raw["wiped_files_sha256"], dict):
            return False
        body = {
            "firm_id": raw["firm_id"],
            "deal_id": raw["deal_id"],
            "purged_at_utc": raw["purged_at_utc"],
            "wiped_files_sha256": raw["wiped_files_sha256"],
        }
        expected_hash = canonical_hash(body)
        cert_hash = raw["certificate_hash"]
        if not isinstance(cert_hash, str) or not hmac.compare_digest(expected_hash, cert_hash):
            return False
        hmac_payload = {**body, "certificate_hash": expected_hash}
        expected_hmac = compute_domain_hmac(self._master_secret, DOMAIN_WL_PURGE_CERT, hmac_payload)
        if not isinstance(raw["hmac_hex"], str) or not hmac.compare_digest(expected_hmac, raw["hmac_hex"]):
            return False
        signer_id = raw.get("ed25519_signer_id")
        sig = raw.get("ed25519_signature")
        if (signer_id is None) != (sig is None):
            return False
        if signer_registry is not None:
            if not isinstance(signer_id, str) or not isinstance(sig, str):
                return False
            return signer_registry.verify_principal(signer_id, DOMAIN_WL_PURGE_CERT, hmac_payload, sig)
        return True
