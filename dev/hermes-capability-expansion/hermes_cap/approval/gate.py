"""
ApprovalGate — Ed25519 asymmetric approval signatures.

Security model (F-01 fix):
  - Mission Control holds the Ed25519 PRIVATE key (32 bytes, never shared).
  - HERMES holds only the Ed25519 PUBLIC key (32 bytes) for verification.
  - A valid signature is physically impossible to forge without the private key.
  - The signed message binds: cap_id | version | approved_at | manifest_hash
    so the approval is tied to a specific code hash and permission scope.
  - Self-approval by HERMES is cryptographically impossible.
"""

import dataclasses
import hashlib
import json
from datetime import datetime, timezone
from typing import Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from hermes_cap.killswitch import is_capability_expansion_enabled, is_shadow_mode_enabled
from hermes_cap.registry.schema import (
    ApprovalRecord,
    CapabilityDefinition,
    CapabilityStatus,
)


class ApprovalGate:
    """
    Mission Control approval gate — Ed25519 asymmetric signing.

    Key separation:
      - MC: generate_mc_key() → 32-byte private key (NEVER given to HERMES)
      - MC: get_public_key_bytes(private_key_bytes) → 32-byte public key (given to HERMES)
      - MC: create_approval_record(cap, private_key_bytes) → signs approval
      - HERMES: can_execute(cap, public_key_bytes) → verifies signature only
    """

    @staticmethod
    def generate_mc_key() -> bytes:
        """Generate a fresh Ed25519 private key for Mission Control. 32 bytes raw."""
        private_key = Ed25519PrivateKey.generate()
        return private_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())

    @staticmethod
    def get_public_key_bytes(private_key_bytes: bytes) -> bytes:
        """
        Derive the Ed25519 PUBLIC verification key from the private key.
        This is the ONLY key HERMES should receive. 32 bytes raw.
        """
        private_key = Ed25519PrivateKey.from_private_bytes(private_key_bytes)
        return private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)

    @staticmethod
    def _approval_message(
        cap_id: str, version: str, approved_at: str, manifest_hash: str
    ) -> bytes:
        """
        The exact bytes Mission Control signs.
        Binds: capability identity, version, timestamp, AND manifest hash
        (which covers permissions, parameters, bwrap_policy, implementation).
        Any change to the capability definition produces a different manifest_hash
        and therefore invalidates the existing approval.
        """
        return f"{cap_id}|{version}|{approved_at}|{manifest_hash}".encode("utf-8")

    def generate_manifest(self, cap: CapabilityDefinition) -> dict:
        """
        Canonical manifest Mission Control reviews before signing.
        Contains all security-relevant fields — no undocumented side effects possible.
        """
        return {
            "review_type": "capability_approval",
            "cap_id": cap.id,
            "cap_name": cap.name,
            "version": cap.version,
            "description": cap.description,
            "status_at_submission": cap.status.value,
            "parameters": [
                {
                    "name": p.name,
                    "type": p.type,
                    "description": p.description,
                    "required": p.required,
                    "enum_values": p.enum_values,
                    "default": p.default,
                    "max_length": p.max_length,
                    "min_value": p.min_value,
                    "max_value": p.max_value,
                    "path_constraint": (
                        dataclasses.asdict(p.path_constraint) if p.path_constraint else None
                    ),
                }
                for p in cap.parameters
            ],
            "side_effects": cap.side_effects,
            "permissions": {
                "file_read": cap.permissions.file_read,
                "file_write": cap.permissions.file_write,
                "network": cap.permissions.network,
                "subprocess": cap.permissions.subprocess,
                "env_vars": cap.permissions.env_vars,
            },
            "resource_limits": {
                "timeout_seconds": cap.resource_limits.timeout_seconds,
                "max_memory_mb": cap.resource_limits.max_memory_mb,
                "max_cpu_seconds": cap.resource_limits.max_cpu_seconds,
                "max_output_bytes": cap.resource_limits.max_output_bytes,
            },
            "bwrap_policy": {
                "bind_ro": cap.bwrap_policy.bind_ro,
                "bind_rw": cap.bwrap_policy.bind_rw,
                "unshare_net": cap.bwrap_policy.unshare_net,
                "unshare_pid": cap.bwrap_policy.unshare_pid,
                "unshare_ipc": cap.bwrap_policy.unshare_ipc,
                "new_session": cap.bwrap_policy.new_session,
                "die_with_parent": cap.bwrap_policy.die_with_parent,
            },
            "implementation_kind": cap.implementation.kind if cap.implementation else None,
            "implementation_command": (
                cap.implementation.module_or_command if cap.implementation else None
            ),
            "implementation_entrypoint": (
                cap.implementation.entrypoint if cap.implementation else None
            ),
            "implementation_code_sha256": (
                cap.implementation.code_sha256 if cap.implementation else None
            ),
        }

    def manifest_hash(self, cap: CapabilityDefinition) -> str:
        """
        SHA-256 of the security-relevant fields only.

        Status is intentionally excluded: PENDING_REVIEW → APPROVED → ACTIVE are
        legitimate lifecycle transitions that must NOT invalidate an existing approval.
        Only changes to permissions, parameters, resource limits, bwrap policy, or
        implementation require re-approval.
        """
        m = self.generate_manifest(cap)
        hashable = {
            "cap_id": m["cap_id"],
            "cap_name": m["cap_name"],
            "version": m["version"],
            "description": m["description"],
            "parameters": m["parameters"],
            "side_effects": m["side_effects"],
            "permissions": m["permissions"],
            "resource_limits": m["resource_limits"],
            "bwrap_policy": m["bwrap_policy"],
            "implementation_kind": m["implementation_kind"],
            "implementation_command": m["implementation_command"],
        }
        # Entry point and code hash are always part of the hash, so an approval
        # is bound to the exact source code (None when no code hash is recorded).
        hashable["implementation_entrypoint"] = m["implementation_entrypoint"]
        hashable["implementation_code_sha256"] = m["implementation_code_sha256"]
        canonical = json.dumps(hashable, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    def create_approval_record(
        self, cap: CapabilityDefinition, mc_key: bytes, notes: str = ""
    ) -> ApprovalRecord:
        """
        Called by Mission Control ONLY.
        Signs with Ed25519 private key. Approval is bound to cap_id, version,
        timestamp, AND manifest_hash (permissions + code hash).

        Args:
            cap: The capability being approved (must be in PENDING_REVIEW status).
            mc_key: 32-byte Ed25519 PRIVATE key — held exclusively by Mission Control.
            notes: Optional review notes.

        Returns:
            ApprovalRecord with Ed25519 signature (128 hex chars in approval_token).
        """
        approved_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        mhash = self.manifest_hash(cap)
        msg = self._approval_message(cap.id, cap.version, approved_at, mhash)
        private_key = Ed25519PrivateKey.from_private_bytes(mc_key)
        sig_bytes = private_key.sign(msg)
        return ApprovalRecord(
            approved_by="mission_control",
            approved_at=approved_at,
            approval_token=sig_bytes.hex(),   # 64 bytes → 128 hex chars
            manifest_hash=mhash,
            notes=notes,
            signature_algorithm="ed25519",
        )

    def verify_signature(
        self,
        token: str,
        cap_id: str,
        version: str,
        approved_at: str,
        manifest_hash: str,
        public_key_bytes: bytes,
    ) -> bool:
        """
        Verify Ed25519 signature using the PUBLIC key only.
        Returns True iff the signature was created with the matching private key.
        HERMES can call this — it cannot forge a signature without the private key.
        """
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            public_key = Ed25519PublicKey.from_public_bytes(public_key_bytes)
            sig_bytes = bytes.fromhex(token)
            msg = self._approval_message(cap_id, version, approved_at, manifest_hash)
            public_key.verify(sig_bytes, msg)
            return True
        except (InvalidSignature, ValueError, Exception):
            return False

    def verify_approval(
        self,
        cap: CapabilityDefinition,
        token: str,
        approved_at: str,
        public_key_bytes: Optional[bytes],
    ) -> tuple[bool, str]:
        """
        Fail-closed check of a Mission Control approval for ``cap``.

        Returns (True, "ok") only if a 32-byte MC public key is configured AND
        the token is a valid Ed25519 signature over
        cap_id|version|approved_at|manifest_hash, where manifest_hash is
        re-computed here from the stored definition. There is no format-only
        acceptance and no fallback of any kind.
        """
        if not public_key_bytes or len(public_key_bytes) != 32:
            return False, (
                "kein gueltiger oeffentlicher Mission-Control-Schluessel konfiguriert "
                "- kryptografische Freigabe wird verweigert"
            )
        if not isinstance(token, str) or len(token) != 128:
            return False, "Signatur muss aus 128 Hex-Zeichen bestehen (Ed25519)"
        try:
            bytes.fromhex(token)
        except ValueError:
            return False, "Signatur ist kein gueltiges Hex"
        try:
            ts = datetime.fromisoformat(approved_at.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            return False, "approved_at ist kein gueltiger ISO-Zeitstempel"
        if ts.tzinfo is None:
            return False, "approved_at braucht eine Zeitzone (UTC, Suffix Z)"
        if (ts - datetime.now(timezone.utc)).total_seconds() > 300:
            return False, "approved_at liegt in der Zukunft"
        if not self.verify_signature(
            token, cap.id, cap.version, approved_at, self.manifest_hash(cap), public_key_bytes
        ):
            return False, (
                "Ed25519-Signatur ungueltig - falscher Schluessel, falscher Zeitstempel "
                "oder die Faehigkeit wurde seit der Signatur veraendert"
            )
        return True, "ok"

    def can_execute(
        self, cap: CapabilityDefinition, public_key_bytes: bytes
    ) -> tuple[bool, str]:
        """
        Returns (True, "ok") only when ALL conditions hold:
          1. status is ACTIVE
          2. approval record exists with non-empty token and approved_at
          3. signature_algorithm is "ed25519"
          4. Ed25519 signature is cryptographically valid against public key
          5. manifest_hash in record matches re-computed manifest (permissions unchanged)

        HERMES holds only public_key_bytes — it cannot forge an approval.
        Any field in any failure path returns (False, reason) — no silent failures.
        """
        # Kill switch: central deactivation of the entire Capability Expansion (Point 7).
        enabled, ks_reason = is_capability_expansion_enabled()
        if not enabled:
            return False, ks_reason

        # Shadow mode: development pipeline runs; execution always blocked until MC activates.
        shadow, shadow_reason = is_shadow_mode_enabled()
        if shadow:
            return False, shadow_reason

        if cap.status != CapabilityStatus.ACTIVE:
            return False, (
                f"capability status is {cap.status.value!r}, must be 'active'"
            )

        if not cap.approval:
            return False, "no approval record on capability"

        if not cap.approval.approval_token:
            return False, "approval_token is empty"

        if not cap.approval.approved_at:
            return False, "approved_at is empty"

        if cap.approval.signature_algorithm != "ed25519":
            return False, (
                f"signature_algorithm is {cap.approval.signature_algorithm!r}, "
                "must be 'ed25519' — legacy HMAC tokens are not accepted"
            )

        # Verify manifest hash has not changed since approval (permissions/code drift check)
        current_manifest_hash = self.manifest_hash(cap)
        if cap.approval.manifest_hash != current_manifest_hash:
            return False, (
                "manifest_hash mismatch — capability definition changed since approval; "
                "re-approval required"
            )

        sig_valid = self.verify_signature(
            cap.approval.approval_token,
            cap.id,
            cap.version,
            cap.approval.approved_at,
            cap.approval.manifest_hash,
            public_key_bytes,
        )
        if not sig_valid:
            return False, (
                "Ed25519 signature verification failed — "
                "token is invalid, forged, or signed with a different key"
            )

        return True, "ok"
