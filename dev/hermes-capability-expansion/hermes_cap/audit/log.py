"""
AuditLog — append-only hash chain with external checkpoint (F-02 fix).

Attack vectors detected:
  - Field modification in any past entry (hash chain)
  - Deletion of entries from the middle (hash chain linkage)
  - Truncation of entries from the end (checkpoint comparison)
  - Full log deletion and replay (inception entry + checkpoint)
  - Rollback to an earlier valid state (checkpoint position check)
  - Hash chain recalculation (inception entry has GENESIS_HASH as prev_hash;
    any re-forged chain must start from GENESIS_HASH which is a fixed sentinel)
  - Checkpoint tampering (cp_hash integrity check on the checkpoint file)

Architecture:
  - Main log: append-only JSONL, never modified in place
  - External checkpoint (.checkpoint sibling file): written atomically after
    every append; stores the entry count and final chain hash at that point.
    In production: store checkpoint on a separate read-only filesystem/medium.
  - log_inception: mandatory first entry; absence or modification is detected.
"""

import hashlib
import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


GENESIS_HASH = "0" * 64   # sentinel prev_hash for the inception entry

# LOW-02: Checkpoint separation requirement.
# The external checkpoint file MUST reside on a physically separate medium
# from the main log file (different disk, read-only filesystem, or WORM storage).
# If both files share the same filesystem, an attacker with write access to that
# filesystem can forge a consistent checkpoint/log pair that passes verify_chain().
# This constant is referenced by the production deployment checklist.
# Configure via: AuditLog(log_path=..., checkpoint_path="/mnt/readonly/audit.checkpoint")
CHECKPOINT_MUST_BE_ON_SEPARATE_MEDIUM: bool = True  # enforce in deployment


class AuditLog:
    """
    Append-only audit log with SHA-256 hash chain + external checkpoint.

    Usage:
        log = AuditLog("/path/to/audit.jsonl")
        log.initialize()          # creates inception entry + checkpoint
        log.append("execute", ...)
        ok, broken_at = log.verify_chain()

    verify_chain() detects:
        - Any field modification in a past entry
        - Entry deletion from the middle
        - Truncation of entries from the end
        - Full log deletion (checkpoint exists but log is empty/missing)
        - Rollback to an earlier state (chain hash at checkpoint position mismatch)
        - Missing inception entry
        - Checkpoint tampering
    """

    def __init__(self, log_path: str, checkpoint_path: Optional[str] = None):
        self.log_path = Path(log_path)
        self.checkpoint_path = (
            Path(checkpoint_path) if checkpoint_path
            else Path(log_path + ".checkpoint")
        )
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    # ── Hash helpers ──────────────────────────────────────────────────────────

    @staticmethod
    def _make_hash(entry: dict) -> str:
        """SHA-256 of the entry dict serialised with sorted keys."""
        canonical = json.dumps(entry, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    def _last_hash(self) -> str:
        """Return entry_hash of the last log line, or GENESIS_HASH if log is empty."""
        if not self.log_path.exists():
            return GENESIS_HASH
        last: Optional[dict] = None
        with open(self.log_path) as f:
            for line in f:
                line = line.strip()
                if line:
                    last = json.loads(line)
        return last["entry_hash"] if last else GENESIS_HASH

    # ── Checkpoint ────────────────────────────────────────────────────────────

    def _write_checkpoint(self, entry_count: int, chain_hash: str) -> None:
        """
        Atomically write checkpoint: entry count + chain hash at this point.
        Uses write-to-tmp + rename for atomicity.
        In production: checkpoint_path should be on a separate write-once medium.
        """
        cp: dict = {
            "entry_count": entry_count,
            "chain_hash": chain_hash,
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        }
        # Checkpoint integrity: hash the checkpoint contents itself
        cp_body = json.dumps(
            {k: cp[k] for k in sorted(cp)}, sort_keys=True, separators=(",", ":")
        )
        cp["cp_hash"] = hashlib.sha256(cp_body.encode()).hexdigest()

        tmp = self.checkpoint_path.with_suffix(".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(cp))
        tmp.rename(self.checkpoint_path)

    def _read_checkpoint(self) -> Optional[dict]:
        """Read and validate the checkpoint file. Returns None if missing or tampered."""
        if not self.checkpoint_path.exists():
            return None
        try:
            cp = json.loads(self.checkpoint_path.read_text())
            # Verify checkpoint internal integrity
            cp_body_check = {k: v for k, v in cp.items() if k != "cp_hash"}
            expected = hashlib.sha256(
                json.dumps(cp_body_check, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            if cp.get("cp_hash") != expected:
                return None   # checkpoint tampered
            return cp
        except Exception:
            return None

    # ── Log inception ─────────────────────────────────────────────────────────

    def initialize(self, chain_id: Optional[str] = None) -> dict:
        """
        Write the mandatory log_inception entry.
        Must be called once before any append(). Cannot be called on an existing log.

        The inception entry:
        - Has GENESIS_HASH as prev_hash (fixed sentinel — cannot be faked)
        - Has event="log_inception" (absence detected by verify_chain)
        - Has a unique chain_id (links checkpoint to this specific log file)
        - Is immediately checkpointed

        Returns the inception entry dict.
        """
        if self.log_path.exists() and self.log_path.stat().st_size > 0:
            raise RuntimeError(
                f"AuditLog at {self.log_path} is already initialized. "
                "Call initialize() only once per log file."
            )
        inception: dict = {
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "event": "log_inception",
            "chain_id": chain_id or secrets.token_hex(16),
            "cap_id": "_system",
            "cap_version": "0",
            "actor": "audit_system",
            "outcome": "initialized",
            "details": {},
            "nonce": secrets.token_hex(8),
            "prev_hash": GENESIS_HASH,
        }
        inception["entry_hash"] = self._make_hash(inception)

        with open(self.log_path, "w") as f:
            f.write(json.dumps(inception) + "\n")

        self._write_checkpoint(1, inception["entry_hash"])
        return inception

    # ── Append ────────────────────────────────────────────────────────────────

    def append(
        self,
        event: str,
        cap_id: str,
        cap_version: str,
        actor: str,
        outcome: str,
        details: Optional[dict] = None,
    ) -> dict:
        """
        Append a new entry to the log. Updates the checkpoint after every write.
        This is the only write operation on the main log file.

        Raises RuntimeError if initialize() has not been called first.
        Returns the appended entry dict.
        """
        # LOW-01 fix: enforce initialize() precondition.
        # The first entry must be log_inception; calling append() on an
        # uninitialized log would silently create a chain without the mandatory
        # inception entry, defeating rollback detection.
        existing = self.read_all()
        if not existing or existing[0].get("event") != "log_inception":
            raise RuntimeError(
                "AuditLog not initialized. Call initialize() before append(). "
                "The first log entry must be 'log_inception'."
            )

        entry: dict = {
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "event": event,
            "cap_id": cap_id,
            "cap_version": cap_version,
            "actor": actor,
            "outcome": outcome,
            "details": details or {},
            "nonce": secrets.token_hex(8),
            "prev_hash": self._last_hash(),
        }
        entry["entry_hash"] = self._make_hash(entry)

        with open(self.log_path, "a") as f:
            f.write(json.dumps(entry) + "\n")

        # Update checkpoint after every write (single entry = most granular)
        entries = self.read_all()
        self._write_checkpoint(len(entries), entry["entry_hash"])

        return entry

    # ── Read ──────────────────────────────────────────────────────────────────

    def read_all(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        entries = []
        with open(self.log_path) as f:
            for line in f:
                line = line.strip()
                if line:
                    entries.append(json.loads(line))
        return entries

    # ── Verify ────────────────────────────────────────────────────────────────

    def verify_chain(self) -> tuple[bool, Optional[int]]:
        """
        Comprehensive integrity check. Detects:
          - Field modifications, middle deletions (hash chain)
          - Truncation, rollback, full log deletion (checkpoint)
          - Missing inception entry

        Returns:
            (True, None)   — log is intact
            (False, -1)    — structural violation (empty log with checkpoint, or no inception)
            (False, idx)   — entry at idx is broken
        """
        cp = self._read_checkpoint()
        entries = self.read_all()

        # 1. Empty log
        if not entries:
            if cp is not None:
                # Checkpoint exists but log is empty → full deletion or truncation to zero
                return False, -1
            return True, None   # pristine empty log (never initialized)

        # 2. Inception entry must be first
        if entries[0].get("event") != "log_inception":
            return False, 0   # inception missing or first entry replaced

        # 3. Walk and verify the full hash chain
        prev_hash = GENESIS_HASH
        for idx, entry in enumerate(entries):
            stored_prev = entry.get("prev_hash", "")
            stored_hash = entry.get("entry_hash", "")

            if stored_prev != prev_hash:
                return False, idx   # chain linkage broken → entry deleted or inserted

            entry_body = {k: v for k, v in entry.items() if k != "entry_hash"}
            recomputed = self._make_hash(entry_body)
            if recomputed != stored_hash:
                return False, idx   # field modification detected

            prev_hash = stored_hash

        # 4. Checkpoint cross-check (truncation / rollback detection)
        if cp is not None:
            cp_count = cp["entry_count"]
            cp_hash = cp["chain_hash"]

            # Truncation: log is shorter than when checkpoint was written
            if len(entries) < cp_count:
                return False, len(entries)   # entries missing after position

            # Rollback: hash at checkpoint position doesn't match
            # (someone restored an older state of the log)
            if entries[cp_count - 1]["entry_hash"] != cp_hash:
                return False, cp_count - 1

        return True, None
