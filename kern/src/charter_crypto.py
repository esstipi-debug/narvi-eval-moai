"""Ed25519 Charter verification and Segregation of Duties (Layer 1).

Reuses the exact ``DOMAIN_CHARTER = "NARVI_CHARTER_V1|"`` domain-separation tag
and canonical deterministic JSON serialization from ``erp-control-seam`` so
executive Charters cannot be forged or silently edited on disk, and
``UNTRUSTED_AI`` actions enforce Segregation of Duties unless explicitly
overridden by the envelope owner.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from nosilo_core import edge_policy

DOMAIN_CHARTER = "NARVI_CHARTER_V1|"


def canonical_json_bytes(obj: Any) -> bytes:
    """Deterministic UTF-8 JSON bytes (sorted keys, compact separators, strict no-NaN)."""
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return text.encode("utf-8")


def canonical_hash(obj: Any) -> str:
    """SHA-256 hex digest of :func:`canonical_json_bytes`."""
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


@dataclass(frozen=True)
class Ed25519KeyPair:
    """Ed25519 keypair for a named principal or executive Charter signer."""

    principal_id: str
    private_key: Ed25519PrivateKey
    public_key: Ed25519PublicKey

    @classmethod
    def generate(cls, principal_id: str) -> Ed25519KeyPair:
        if not isinstance(principal_id, str) or not principal_id.strip():
            raise ValueError("principal_id must be non-empty")
        priv = Ed25519PrivateKey.generate()
        return cls(principal_id=principal_id.strip(), private_key=priv, public_key=priv.public_key())

    def sign(self, domain_tag: str, obj: Any) -> str:
        """Sign ``domain_tag || canonical_json_bytes(obj)`` returning ASCII base64."""
        msg = domain_tag.encode("ascii") + canonical_json_bytes(obj)
        return base64.b64encode(self.private_key.sign(msg)).decode("ascii")


def verify_ed25519(public_key: Ed25519PublicKey, domain_tag: str, obj: Any, signature_b64: str) -> bool:
    """Verify an Ed25519 signature under ``domain_tag``; fails closed on any error."""
    try:
        sig = base64.b64decode(signature_b64.encode("ascii"), validate=True)
        msg = domain_tag.encode("ascii") + canonical_json_bytes(obj)
        public_key.verify(sig, msg)
        return True
    except (InvalidSignature, ValueError, TypeError, AttributeError):
        return False


class Ed25519KeyRegistry:
    """Registry mapping ``principal_id`` -> ``Ed25519PublicKey``."""

    def __init__(self, keys: Mapping[str, Ed25519PublicKey] | None = None) -> None:
        self._keys: dict[str, Ed25519PublicKey] = dict(keys or {})

    def register(self, principal_id: str, public_key: Ed25519PublicKey) -> None:
        pid = principal_id.strip()
        if not pid:
            raise ValueError("principal_id cannot be blank")
        self._keys[pid] = public_key

    def register_keypair(self, kp: Any) -> None:
        """Register an :class:`Ed25519KeyPair` or compatible ``erp_control_seam.crypto.KeyPair``."""
        self.register(kp.principal_id, kp.public_key)

    def get(self, principal_id: str) -> Ed25519PublicKey | None:
        return self._keys.get(principal_id)

    def verify_principal(
        self,
        principal_id: str,
        domain_tag: str,
        obj: Any,
        signature_b64: str | None,
    ) -> bool:
        pub = self._keys.get(principal_id)
        if pub is None or not signature_b64:
            return False
        return verify_ed25519(pub, domain_tag, obj, signature_b64)


class Ed25519CharterVerifier:
    """``edge_policy.CharterVerifier`` backed by Ed25519 signatures and ``DOMAIN_CHARTER``."""

    def __init__(self, key_registry: Ed25519KeyRegistry | Mapping[str, Ed25519PublicKey] | Any) -> None:
        if isinstance(key_registry, Mapping) and not hasattr(key_registry, "verify_principal"):
            self._registry = Ed25519KeyRegistry(key_registry)
        else:
            self._registry = key_registry

    def verify_charter(self, charter: edge_policy.Charter) -> bool:
        """Fail closed when signers are empty, SoD flag is invalid, or Ed25519 signature fails."""
        if len(charter.signers) < 1:
            return False
        if not isinstance(charter.require_sod_for_untrusted_ai, bool):
            return False
        if not str(charter.signed_by).strip() or not charter.signature_ed25519:
            return False
        try:
            body = charter.canonical_body()
            return bool(
                self._registry.verify_principal(
                    charter.signed_by,
                    DOMAIN_CHARTER,
                    body,
                    charter.signature_ed25519,
                )
            )
        except (ValueError, TypeError, AttributeError):
            return False


class DefaultSoDVerifier:
    """``edge_policy.SoDVerifier`` enforcing Segregation of Duties on ``UNTRUSTED_AI``."""

    def __init__(
        self,
        envelope_owners: Mapping[str, str] | None = None,
        *,
        policy: edge_policy.EdgePolicy | None = None,
    ) -> None:
        owners: dict[str, str] = {}
        if policy is not None:
            for field_name, band in policy.envelopes.items():
                owners[field_name] = band.owner
        if envelope_owners is not None:
            owners.update(envelope_owners)
        self._owners = owners

    def check_sod(
        self,
        *,
        charter: edge_policy.Charter,
        field: str,
        source_taint: str,
        initiator_id: str | None,
        approver_id: str,
        override_reason: str | None,
    ) -> str | None:
        """Return an error reason string on SoD violation, or ``None`` when permitted."""
        taint_norm = str(source_taint or "").strip().upper()
        if not charter.require_sod_for_untrusted_ai or taint_norm != "UNTRUSTED_AI":
            return None
        if initiator_id is None or not str(initiator_id).strip():
            return (
                "SOD_INITIATOR_REQUIRED: UNTRUSTED_AI operations require a non-empty "
                "initiator_id for Segregation of Duties."
            )
        owner = self._owners.get(field)
        if override_reason is not None and not str(override_reason).strip():
            return "SOD_SELF_APPROVAL_FORBIDDEN: Owner SoD override requires a non-empty reason."
        if override_reason is not None and (owner is None or approver_id != owner):
            return (
                "SOD_OVERRIDE_OWNER_ONLY: Only the envelope owner may exercise an SoD "
                f"override for {field!r}; got {approver_id!r}."
            )
        if not str(approver_id or "").strip():
            return "SOD_APPROVER_REQUIRED: UNTRUSTED_AI requires a named human approver."
        if approver_id == initiator_id:
            if owner is not None and approver_id == owner and override_reason is not None:
                return None
            return (
                f"SOD_SELF_APPROVAL_FORBIDDEN: Principal {approver_id!r} cannot self-approve "
                "an UNTRUSTED_AI item they initiated without envelope owner override."
            )
        return None


def sign_edge_charter(charter: edge_policy.Charter, keypair: Ed25519KeyPair | Any) -> edge_policy.Charter:
    """Return a copy of ``charter`` signed with ``keypair`` under ``DOMAIN_CHARTER``."""
    signed_by = charter.signed_by.strip() if isinstance(charter.signed_by, str) else ""
    if signed_by and signed_by != keypair.principal_id:
        raise ValueError(
            f"Charter signed_by ({charter.signed_by!r}) does not match keypair principal ({keypair.principal_id!r})"
        )
    target = charter if signed_by else replace(charter, signed_by=keypair.principal_id)
    signature = keypair.sign(DOMAIN_CHARTER, target.canonical_body())
    return replace(target, signature_ed25519=signature)
