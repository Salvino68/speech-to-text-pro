"""
Tests for AuditLog — append-only hash chain with external checkpoint (F-02).

BREAKING CHANGES from previous API:
  - initialize() must be called before append()
  - verify_chain() on an uninitialized log returns (False, 0) if any entries present
  - verify_chain() on empty log with checkpoint returns (False, -1) [full deletion]
  - Checkpoint is updated after every append

New attack detection verified here:
  - Full log deletion (checkpoint survives)
  - Truncation from the end (fewer entries than checkpoint expects)
  - Hash chain recalculation (inception prev_hash sentinel)
  - State rollback to earlier version (checkpoint cross-check)
  - Checkpoint tampering (cp_hash integrity)
"""

import hashlib
import json
import pytest

from hermes_cap.audit.log import AuditLog, GENESIS_HASH


@pytest.fixture
def log(tmp_path):
    l = AuditLog(str(tmp_path / "audit.jsonl"))
    l.initialize()
    return l


@pytest.fixture
def raw_log(tmp_path):
    """Un-initialized log — for testing error paths."""
    return AuditLog(str(tmp_path / "raw_audit.jsonl"))


# ── Initialization ─────────────────────────────────────────────────────────────

class TestInitialize:
    def test_initialize_creates_inception_entry(self, raw_log):
        entry = raw_log.initialize()
        assert entry["event"] == "log_inception"
        assert entry["prev_hash"] == GENESIS_HASH
        assert "chain_id" in entry
        assert "entry_hash" in entry

    def test_initialize_creates_checkpoint(self, raw_log):
        raw_log.initialize()
        assert raw_log.checkpoint_path.exists()

    def test_checkpoint_has_entry_count_1(self, raw_log):
        raw_log.initialize()
        cp = raw_log._read_checkpoint()
        assert cp is not None
        assert cp["entry_count"] == 1

    def test_cannot_initialize_twice(self, raw_log):
        raw_log.initialize()
        with pytest.raises(RuntimeError, match="already initialized"):
            raw_log.initialize()

    def test_inception_entry_is_first_in_read_all(self, raw_log):
        raw_log.initialize()
        entries = raw_log.read_all()
        assert len(entries) == 1
        assert entries[0]["event"] == "log_inception"

    def test_chain_id_set_explicitly(self, raw_log):
        raw_log.initialize(chain_id="test-chain-123")
        entries = raw_log.read_all()
        assert entries[0]["chain_id"] == "test-chain-123"

    def test_empty_log_reads_valid_before_init(self, raw_log):
        """Pristine empty log (never initialized) is valid."""
        ok, bad_idx = raw_log.verify_chain()
        assert ok
        assert bad_idx is None


# ── Append ─────────────────────────────────────────────────────────────────────

class TestAppend:
    def test_append_returns_entry(self, log):
        entry = log.append(
            event="capability_registered",
            cap_id="test.cap",
            cap_version="1.0.0",
            actor="hermes",
            outcome="ok",
        )
        assert entry["event"] == "capability_registered"
        assert entry["cap_id"] == "test.cap"
        assert "ts" in entry
        assert "nonce" in entry
        assert "entry_hash" in entry

    def test_first_append_links_to_inception(self, log):
        inception = log.read_all()[0]
        entry = log.append("test", "cap", "1.0", "hermes", "ok")
        assert entry["prev_hash"] == inception["entry_hash"]

    def test_second_append_links_to_first_append(self, log):
        e1 = log.append("event1", "cap", "1.0", "hermes", "ok")
        e2 = log.append("event2", "cap", "1.0", "hermes", "ok")
        assert e2["prev_hash"] == e1["entry_hash"]

    def test_read_all_returns_inception_plus_appended(self, log):
        for i in range(5):
            log.append(f"event{i}", "cap", "1.0", "hermes", "ok")
        entries = log.read_all()
        assert len(entries) == 6   # 1 inception + 5 appended

    def test_checkpoint_updates_after_append(self, log):
        log.append("event", "cap", "1.0", "hermes", "ok")
        cp = log._read_checkpoint()
        assert cp is not None
        assert cp["entry_count"] == 2   # inception + 1

    def test_empty_log_reads_empty(self, raw_log):
        assert raw_log.read_all() == []


# ── verify_chain — normal operation ───────────────────────────────────────────

class TestVerifyChain:
    def test_empty_log_valid(self, raw_log):
        ok, bad_idx = raw_log.verify_chain()
        assert ok
        assert bad_idx is None

    def test_initialized_only_valid(self, raw_log):
        raw_log.initialize()
        ok, bad_idx = raw_log.verify_chain()
        assert ok
        assert bad_idx is None

    def test_single_append_valid(self, log):
        log.append("event", "cap", "1.0", "hermes", "ok")
        ok, bad_idx = log.verify_chain()
        assert ok

    def test_multiple_appends_valid(self, log):
        for i in range(10):
            log.append(f"e{i}", "cap", "1.0", "hermes", "ok")
        ok, bad_idx = log.verify_chain()
        assert ok

    def test_tampered_field_detected(self, log):
        """Modifying any field breaks the hash chain."""
        for i in range(3):
            log.append(f"e{i}", "cap", "1.0", "hermes", "ok")

        lines = log.log_path.read_text().splitlines()
        entry = json.loads(lines[2])   # second appended entry (index 2, after inception)
        entry["outcome"] = "tampered"
        lines[2] = json.dumps(entry)
        log.log_path.write_text("\n".join(lines) + "\n")

        ok, bad_idx = log.verify_chain()
        assert not ok
        assert bad_idx == 2

    def test_deleted_middle_entry_detected(self, log):
        """Removing an entry breaks the chain at the next entry."""
        for i in range(3):
            log.append(f"e{i}", "cap", "1.0", "hermes", "ok")

        lines = log.log_path.read_text().splitlines()
        # Remove inception[0], e0[1] → keep [0, 2, 3] (inception, e1, e2)
        lines = [lines[0], lines[2], lines[3]]
        log.log_path.write_text("\n".join(lines) + "\n")

        ok, bad_idx = log.verify_chain()
        assert not ok
        assert bad_idx == 1   # e1 now has wrong prev_hash

    def test_prepended_fake_entry_detected(self, log):
        """Inserting a fabricated entry before inception fails inception check."""
        log.append("real_event", "cap", "1.0", "hermes", "ok")
        lines = log.log_path.read_text().splitlines()

        fake = {
            "ts": "2000-01-01T00:00:00Z",
            "event": "injected",
            "cap_id": "cap",
            "cap_version": "1.0",
            "actor": "attacker",
            "outcome": "ok",
            "details": {},
            "nonce": "00000000",
            "prev_hash": GENESIS_HASH,
        }
        body = {k: v for k, v in fake.items()}
        fake["entry_hash"] = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

        lines = [json.dumps(fake)] + lines
        log.log_path.write_text("\n".join(lines) + "\n")

        ok, bad_idx = log.verify_chain()
        assert not ok
        assert bad_idx == 0   # event="injected", not "log_inception"


# ── verify_chain — checkpoint-based attack detection (F-02) ───────────────────

class TestCheckpointAttackDetection:
    def test_full_log_deletion_detected(self, log):
        """
        Attacker deletes the entire log file but checkpoint survives.
        verify_chain should detect: checkpoint exists but log is empty.
        """
        log.append("event", "cap", "1.0", "hermes", "ok")
        log.log_path.unlink()   # delete the log file

        ok, bad_idx = log.verify_chain()
        assert not ok
        assert bad_idx == -1   # -1 signals structural violation

    def test_truncation_from_end_detected(self, log):
        """
        Attacker truncates the log from the end (removes last N entries).
        Checkpoint has count=N, log has count<N.
        """
        for i in range(5):
            log.append(f"e{i}", "cap", "1.0", "hermes", "ok")

        lines = log.log_path.read_text().splitlines()
        # Remove last 2 entries (keep inception + 3 out of 5)
        truncated = lines[:-2]
        log.log_path.write_text("\n".join(truncated) + "\n")

        ok, bad_idx = log.verify_chain()
        assert not ok
        # bad_idx should be len(entries) = 4, which is < cp_count=6

    def test_state_rollback_detected(self, log):
        """
        Attacker saves a valid earlier state of the log and restores it.
        Checkpoint remembers the later state → mismatch detected.
        """
        for i in range(3):
            log.append(f"early{i}", "cap", "1.0", "hermes", "ok")

        # Save the current state (4 entries: inception + 3)
        early_state = log.log_path.read_text()

        # Add more entries (advancing the log)
        for i in range(3):
            log.append(f"late{i}", "cap", "1.0", "hermes", "ok")

        # Restore the earlier state (attacker rolls back the log)
        log.log_path.write_text(early_state)

        ok, bad_idx = log.verify_chain()
        # Checkpoint says 7 entries; log only has 4 → truncation detected
        assert not ok

    def test_hash_recalculation_attack_detected(self, log):
        """
        Attacker modifies an entry AND recalculates all subsequent hashes
        to forge a valid chain — but inception entry has GENESIS_HASH as prev_hash,
        so any chain starting from a modified inception is detectable via checkpoint.
        """
        for i in range(3):
            log.append(f"e{i}", "cap", "1.0", "hermes", "ok")

        # Modify the inception entry and recalculate the whole chain
        lines = log.log_path.read_text().splitlines()
        entries = [json.loads(l) for l in lines if l.strip()]

        # Tamper inception
        entries[0]["chain_id"] = "attacker_chain"
        # Recalculate all hashes forward
        for i, entry in enumerate(entries):
            if i == 0:
                entry["prev_hash"] = GENESIS_HASH
            else:
                entry["prev_hash"] = entries[i - 1]["entry_hash"]
            body = {k: v for k, v in entry.items() if k != "entry_hash"}
            entry["entry_hash"] = hashlib.sha256(
                json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()

        # Write back the forged chain
        log.log_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")

        ok, bad_idx = log.verify_chain()
        # Checkpoint cross-check: entries[cp_count-1]["entry_hash"] != cp["chain_hash"]
        assert not ok

    def test_checkpoint_tampering_detected(self, log):
        """Modifying the checkpoint file is detected via cp_hash integrity check."""
        log.append("event", "cap", "1.0", "hermes", "ok")

        cp_text = log.checkpoint_path.read_text()
        cp = json.loads(cp_text)
        cp["entry_count"] = 999   # tamper: claim many more entries
        log.checkpoint_path.write_text(json.dumps(cp))

        # _read_checkpoint should return None for a tampered checkpoint
        result = log._read_checkpoint()
        assert result is None   # tamper detected, returns None

    def test_missing_inception_entry_detected(self, raw_log):
        """
        If the inception entry is replaced/missing, verify_chain detects it
        at index 0 (bad_idx=0).
        """
        raw_log.initialize()
        raw_log.append("event", "cap", "1.0", "hermes", "ok")

        lines = raw_log.log_path.read_text().splitlines()
        entries = [json.loads(l) for l in lines if l.strip()]

        # Replace inception with a regular event
        entries[0]["event"] = "not_inception"
        body = {k: v for k, v in entries[0].items() if k != "entry_hash"}
        entries[0]["entry_hash"] = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

        raw_log.log_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")

        ok, bad_idx = raw_log.verify_chain()
        assert not ok
        assert bad_idx == 0   # inception missing
