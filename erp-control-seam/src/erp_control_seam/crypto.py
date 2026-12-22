"""Separated cryptographic domains and canonical deterministic serialization.

Two primitives, each always bound to an explicit ASCII domain-separation tag, so a signature or
MAC produced for one purpose can never verify for another:

  HMAC-SHA256 (shared secrets, >= 16 bytes)
    DOMAIN_SITE_DEVICE         handheld / sensor -> site node, under the device key
    DOMAIN_SITE_GATEWAY        site node -> server, under the gateway key
    DOMAIN_SERVER_DISPOSITION  server -> site node, the verdict on one gateway envelope
    DOMAIN_BLIND_CHALLENGE     server-issued blind-count challenges
    DOMAIN_QUEUE_CLEARANCE     the approval queue's seal on every command it clears

  Ed25519 (one keypair per named principal)
    DOMAIN_CHARTER             executive Charter
    DOMAIN_APPROVAL            human approval of one ledger command
    DOMAIN_REJECT              human veto of one pending item
    DOMAIN_UNLOCK              release of a reconciliation lock on a purchase order
    DOMAIN_PROMOTION           executive re-arm / promotion of the autonomy controller
    DOMAIN_BREAK_GLASS         supervisor's single-use permit to overflow the quarantine floor

Human proofs carry a single-use nonce and a validity window of at most
`MAX_IRREVERSIBLE_TTL_SECONDS`.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

MIN_HMAC_KEY_BYTES = 16
MAX_IRREVERSIBLE_TTL_SECONDS = 120.0

DOMAIN_SITE_DEVICE = "NARVI_SITE_DEVICE_V1|"
DOMAIN_SITE_GATEWAY = "NARVI_SITE_GATEWAY_V1|"
DOMAIN_SERVER_DISPOSITION = "NARVI_SERVER_DISPOSITION_V1|"
DOMAIN_BLIND_CHALLENGE = "NARVI_BLIND_CHALLENGE_V1|"
DOMAIN_QUEUE_CLEARANCE = "NARVI_QUEUE_CLEARANCE_V1|"
DOMAIN_CHARTER = "NARVI_CHARTER_V1|"
DOMAIN_APPROVAL = "NARVI_APPROVER_CMD_V1|"
DOMAIN_REJECT = "NARVI_REJECT_CMD_V1|"
DOMAIN_UNLOCK = "NARVI_UNLOCK_PO_V1|"
DOMAIN_PROMOTION = "NARVI_PROMOTION_V1|"
DOMAIN_BREAK_GLASS = "NARVI_BREAK_GLASS_V1|"


class CryptoError(Exception):
    """Fail-closed cryptographic verification or configuration error."""


def canonical_json_bytes(obj: Any) -> bytes:
    """Deterministic UTF-8 JSON bytes (sorted keys, compact separators, strict no-NaN)."""
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return text.encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_hash(obj: Any) -> str:
    return sha256_hex(canonical_json_bytes(obj))


def compute_domain_hmac(secret_key: bytes, domain_tag: str, obj: Any) -> str:
    """Fail-closed HMAC-SHA256 bound to an explicit domain separation tag."""
    if not isinstance(secret_key, (bytes, bytearray)) or len(secret_key) < MIN_HMAC_KEY_BYTES:
        raise CryptoError(f"FAIL_CLOSED: HMAC key must be >= {MIN_HMAC_KEY_BYTES} bytes.")
    payload = domain_tag.encode("ascii") + canonical_json_bytes(obj)
    return hmac.new(bytes(secret_key), payload, hashlib.sha256).hexdigest()


def verify_domain_hmac(secret_key: bytes, domain_tag: str, obj: Any, signature_hex: str | None) -> bool:
    """Constant-time comparison; a missing or malformed MAC never verifies."""
    if not isinstance(signature_hex, str) or len(signature_hex) != 64:
        return False
    expected = compute_domain_hmac(secret_key, domain_tag, obj)
    return hmac.compare_digest(expected.lower(), signature_hex.lower())


@dataclass(frozen=True)
class KeyPair:
    """Ed25519 keypair for a named principal or executive charter signer."""

    principal_id: str
    private_key: Ed25519PrivateKey
    public_key: Ed25519PublicKey

    @classmethod
    def generate(cls, principal_id: str) -> "KeyPair":
        if not principal_id or not principal_id.strip():
            raise ValueError("principal_id must be non-empty")
        priv = Ed25519PrivateKey.generate()
        return cls(principal_id=principal_id.strip(), private_key=priv, public_key=priv.public_key())

    def sign(self, domain_tag: str, obj: Any) -> str:
        msg = domain_tag.encode("ascii") + canonical_json_bytes(obj)
        return base64.b64encode(self.private_key.sign(msg)).decode("ascii")


def verify_ed25519(public_key: Ed25519PublicKey, domain_tag: str, obj: Any, signature_b64: str) -> bool:
    try:
        sig = base64.b64decode(signature_b64.encode("ascii"), validate=True)
        msg = domain_tag.encode("ascii") + canonical_json_bytes(obj)
        public_key.verify(sig, msg)
        return True
    except (InvalidSignature, ValueError, TypeError, AttributeError):
        return False


class PublicKeyRegistry:
    """Authoritative registry mapping principal_id -> Ed25519PublicKey (separate from every HMAC secret)."""

    def __init__(self, keys: dict[str, Ed25519PublicKey] | None = None) -> None:
        self._keys: dict[str, Ed25519PublicKey] = dict(keys or {})

    def register(self, principal_id: str, public_key: Ed25519PublicKey) -> None:
        pid = principal_id.strip()
        if not pid:
            raise ValueError("principal_id cannot be blank")
        self._keys[pid] = public_key

    def register_keypair(self, kp: KeyPair) -> None:
        self.register(kp.principal_id, kp.public_key)

    def verify_principal(self, principal_id: str, domain_tag: str, obj: Any, signature_b64: str | None) -> bool:
        pub = self._keys.get(principal_id)
        if pub is None or not signature_b64:
            return False
        return verify_ed25519(pub, domain_tag, obj, signature_b64)
