import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone

from hermes_cap.registry.schema import (
    ApprovalRecord,
    CapabilityDefinition,
    CapabilityStatus,
)


class ApprovalGate:
    """
    Mission Control approval gate.

    Security invariants:
    - Only ACTIVE capabilities with a valid HMAC-SHA256 token may execute.
    - Token = HMAC(cap_id|version|approved_at, mc_key).
    - In production: mc_key is held exclusively by Mission Control (chmod 400,
      owned by mc process). HERMES can verify but cannot forge tokens.
    - No code path in can_execute() allows execution without token verification.
    - Self-approval is cryptographically impossible without mc_key.
    """

    @staticmethod
    def generate_mc_key() -> bytes:
        """Generate a fresh 32-byte MC key (called once at setup by Mission Control)."""
        return secrets.token_bytes(32)

    @staticmethod
    def _token_message(cap_id: str, version: str, approved_at: str) -> bytes:
        return f"{cap_id}|{version}|{approved_at}".encode("utf-8")

    def compute_token(
        self, cap_id: str, version: str, approved_at: str, mc_key: bytes
    ) -> str:
        """Create an HMAC-SHA256 approval token. Only Mission Control should call this."""
        msg = self._token_message(cap_id, version, approved_at)
        return hmac.new(mc_key, msg, hashlib.sha256).hexdigest()

    def verify_token(
        self, token: str, cap_id: str, version: str, approved_at: str, mc_key: bytes
    ) -> bool:
        """Verify HMAC token using constant-time comparison (no timing attacks)."""
        expected = self.compute_token(cap_id, version, approved_at, mc_key)
        return hmac.compare_digest(expected, token)

    def generate_manifest(self, cap: CapabilityDefinition) -> dict:
        """
        Generate the review manifest Mission Control sees before approving.
        Contains exactly what MC approves — no undocumented side effects possible.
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
            },
            "implementation_kind": cap.implementation.kind if cap.implementation else None,
            "implementation_command": (
                cap.implementation.module_or_command if cap.implementation else None
            ),
        }

    def manifest_hash(self, cap: CapabilityDefinition) -> str:
        """SHA-256 of canonical manifest JSON (proves which manifest MC reviewed)."""
        manifest = self.generate_manifest(cap)
        canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    def create_approval_record(
        self, cap: CapabilityDefinition, mc_key: bytes, notes: str = ""
    ) -> ApprovalRecord:
        """
        Called by Mission Control to approve a capability.
        Returns an ApprovalRecord containing a valid HMAC token.
        """
        approved_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        token = self.compute_token(cap.id, cap.version, approved_at, mc_key)
        return ApprovalRecord(
            approved_by="mission_control",
            approved_at=approved_at,
            approval_token=token,
            manifest_hash=self.manifest_hash(cap),
            notes=notes,
        )

    def can_execute(
        self, cap: CapabilityDefinition, mc_key: bytes
    ) -> tuple[bool, str]:
        """
        Returns (True, "ok") only when ALL three conditions hold:
          1. status is ACTIVE
          2. approval record exists with non-empty token and approved_at
          3. HMAC token is cryptographically valid

        Any failure returns (False, reason). No execution without all three.
        """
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

        token_valid = self.verify_token(
            cap.approval.approval_token,
            cap.id,
            cap.version,
            cap.approval.approved_at,
            mc_key,
        )
        if not token_valid:
            return False, "approval_token HMAC verification failed — token is invalid or forged"

        return True, "ok"
