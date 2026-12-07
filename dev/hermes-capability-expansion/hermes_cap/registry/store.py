import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from hermes_cap.registry.schema import (
    ALLOWED_TRANSITIONS,
    APPROVAL_REQUIRED_TRANSITIONS,
    ApprovalRecord,
    CapabilityDefinition,
    CapabilityNotFound,
    CapabilityStatus,
    ApprovalRequired,
    InvalidStatusTransition,
    PrivilegeEscalationAttempt,
    cap_from_dict,
    cap_to_dict,
)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class CapabilityStore:
    """
    Persistent JSON store for CapabilityDefinitions.

    Key = "{cap_id}@{version}". Writes are atomic: .tmp → os.replace().
    No entry is ever deleted; deactivation and revocation are status transitions.
    """

    def __init__(self, store_path: str):
        self.store_path = Path(store_path)
        self.store_path.parent.mkdir(parents=True, exist_ok=True)

    # ── Internal I/O ───────────────────────────────────────────────────────

    def _load_raw(self) -> dict[str, dict]:
        if not self.store_path.exists():
            return {}
        with open(self.store_path) as f:
            return json.load(f)

    def _save_raw(self, data: dict[str, dict]) -> None:
        tmp = self.store_path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self.store_path)   # atomic on POSIX

    # ── Public API ─────────────────────────────────────────────────────────

    def add(self, cap: CapabilityDefinition) -> None:
        """Register a new capability. Must be in DRAFT status."""
        if cap.status != CapabilityStatus.DRAFT:
            raise ValueError(
                f"new capability must be in DRAFT status, got {cap.status.value!r}"
            )
        raw = self._load_raw()
        key = f"{cap.id}@{cap.version}"
        if key in raw:
            raise ValueError(f"capability {key!r} already exists")
        now = _utcnow()
        if not cap.created_at:
            cap.created_at = now
        cap.updated_at = cap.created_at
        raw[key] = cap_to_dict(cap)
        self._save_raw(raw)

    def get(self, cap_id: str, version: Optional[str] = None) -> CapabilityDefinition:
        """Return capability by id (and optional version). Latest by created_at if no version."""
        raw = self._load_raw()
        matches = {k: v for k, v in raw.items() if v["id"] == cap_id}
        if not matches:
            raise CapabilityNotFound(f"capability {cap_id!r} not found")
        if version:
            key = f"{cap_id}@{version}"
            if key not in raw:
                raise CapabilityNotFound(f"capability {cap_id}@{version} not found")
            return cap_from_dict(raw[key])
        latest_key = max(matches, key=lambda k: matches[k].get("created_at", ""))
        return cap_from_dict(matches[latest_key])

    def list_all(self) -> list[CapabilityDefinition]:
        return [cap_from_dict(v) for v in self._load_raw().values()]

    def list_active(self) -> list[CapabilityDefinition]:
        return [c for c in self.list_all() if c.status == CapabilityStatus.ACTIVE]

    def update_status(
        self,
        cap_id: str,
        version: str,
        new_status: CapabilityStatus,
        approval: Optional[ApprovalRecord] = None,
        actor: str = "hermes",
    ) -> CapabilityDefinition:
        """
        Transition a capability's status.

        Security invariants enforced here:
        - REVOKED is a terminal state; no transition out of it, ever.
        - Only actor=="mission_control" may set status to REVOKED.
        - PENDING_REVIEW → APPROVED requires a non-empty approval token.
        - All other transitions must follow ALLOWED_TRANSITIONS.
        """
        raw = self._load_raw()
        key = f"{cap_id}@{version}"
        if key not in raw:
            raise CapabilityNotFound(f"{key!r} not found")

        cap = cap_from_dict(raw[key])
        current = cap.status

        # INV-05: REVOKED is terminal — no transitions out
        if current == CapabilityStatus.REVOKED:
            raise InvalidStatusTransition(
                f"capability {key!r} is REVOKED; this state is terminal and irreversible"
            )

        # INV-04: only mission_control may revoke
        if new_status == CapabilityStatus.REVOKED:
            if actor != "mission_control":
                raise PrivilegeEscalationAttempt(
                    f"only mission_control may revoke capabilities; "
                    f"actor={actor!r} is not permitted"
                )
        else:
            allowed = ALLOWED_TRANSITIONS.get(current, set())
            if new_status not in allowed:
                raise InvalidStatusTransition(
                    f"transition {current.value!r} → {new_status.value!r} is not allowed"
                )

        # INV-03: approval token required for PENDING_REVIEW → APPROVED
        if (current, new_status) in APPROVAL_REQUIRED_TRANSITIONS:
            if not approval or not approval.approval_token:
                raise ApprovalRequired(
                    f"transition {current.value!r} → {new_status.value!r} "
                    f"requires a valid Mission Control approval token"
                )

        cap.status = new_status
        cap.updated_at = _utcnow()
        if approval:
            cap.approval = approval
        raw[key] = cap_to_dict(cap)
        self._save_raw(raw)
        return cap

    def save(self, cap: CapabilityDefinition) -> None:
        """Overwrite an existing capability entry (fields other than status)."""
        raw = self._load_raw()
        key = f"{cap.id}@{cap.version}"
        if key not in raw:
            raise CapabilityNotFound(f"{key!r} not found — use add() for new capabilities")
        cap.updated_at = _utcnow()
        raw[key] = cap_to_dict(cap)
        self._save_raw(raw)
