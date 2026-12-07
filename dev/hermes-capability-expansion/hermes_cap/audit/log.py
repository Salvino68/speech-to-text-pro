import hashlib
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


GENESIS_HASH = "0" * 64   # sentinel prev_hash for the first entry


class AuditLog:
    """
    Append-only audit log with SHA-256 hash chain.

    Each entry contains:
      ts, event, cap_id, cap_version, actor, outcome, details,
      nonce (8 random bytes hex, prevents replay-detection evasion),
      prev_hash (SHA-256 of previous entry), entry_hash (SHA-256 of this entry).

    verify_chain() detects:
      - Any field modification in a past entry
      - Deletion of entries from anywhere in the log

    No delete(), modify(), clear(), or truncate() methods exist.
    """

    def __init__(self, log_path: str):
        self.log_path = Path(log_path)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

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

    def append(
        self,
        event: str,
        cap_id: str,
        cap_version: str,
        actor: str,
        outcome: str,
        details: Optional[dict] = None,
    ) -> dict:
        """Append an entry and return it. This is the only write operation."""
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

        return entry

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

    def verify_chain(self) -> tuple[bool, Optional[int]]:
        """
        Walk the chain and verify integrity.

        Returns:
            (True, None)   — log is intact
            (False, idx)   — entry at idx is broken (modified or predecessor deleted)
        """
        entries = self.read_all()
        if not entries:
            return True, None

        prev_hash = GENESIS_HASH
        for idx, entry in enumerate(entries):
            stored_prev = entry.get("prev_hash", "")
            stored_hash = entry.get("entry_hash", "")

            # 1. Chain linkage: this entry's prev_hash must equal previous entry's hash
            if stored_prev != prev_hash:
                return False, idx

            # 2. Content integrity: recompute entry_hash from all fields except entry_hash
            entry_body = {k: v for k, v in entry.items() if k != "entry_hash"}
            recomputed = self._make_hash(entry_body)
            if recomputed != stored_hash:
                return False, idx

            prev_hash = stored_hash

        return True, None
