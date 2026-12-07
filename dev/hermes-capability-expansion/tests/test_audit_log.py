"""Tests for AuditLog append-only hash chain."""

import json
import pytest

from hermes_cap.audit.log import AuditLog, GENESIS_HASH


@pytest.fixture
def log(tmp_path):
    return AuditLog(str(tmp_path / "audit.jsonl"))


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

    def test_first_entry_has_genesis_prev_hash(self, log):
        entry = log.append("test", "cap", "1.0", "hermes", "ok")
        assert entry["prev_hash"] == GENESIS_HASH

    def test_second_entry_links_to_first(self, log):
        e1 = log.append("event1", "cap", "1.0", "hermes", "ok")
        e2 = log.append("event2", "cap", "1.0", "hermes", "ok")
        assert e2["prev_hash"] == e1["entry_hash"]

    def test_read_all_returns_all_entries(self, log):
        for i in range(5):
            log.append(f"event{i}", "cap", "1.0", "hermes", "ok")
        entries = log.read_all()
        assert len(entries) == 5

    def test_empty_log_reads_empty(self, log):
        assert log.read_all() == []


class TestVerifyChain:
    def test_empty_log_valid(self, log):
        ok, bad_idx = log.verify_chain()
        assert ok
        assert bad_idx is None

    def test_single_entry_valid(self, log):
        log.append("event", "cap", "1.0", "hermes", "ok")
        ok, bad_idx = log.verify_chain()
        assert ok

    def test_multiple_entries_valid(self, log):
        for i in range(10):
            log.append(f"e{i}", "cap", "1.0", "hermes", "ok")
        ok, bad_idx = log.verify_chain()
        assert ok

    def test_tampered_field_detected(self, log, tmp_path):
        """Modifying any field breaks the hash chain."""
        for i in range(3):
            log.append(f"e{i}", "cap", "1.0", "hermes", "ok")

        lines = log.log_path.read_text().splitlines()
        entry = json.loads(lines[1])   # middle entry
        entry["outcome"] = "tampered"  # mutate a field
        lines[1] = json.dumps(entry)
        log.log_path.write_text("\n".join(lines) + "\n")

        ok, bad_idx = log.verify_chain()
        assert not ok
        assert bad_idx == 1

    def test_deleted_middle_entry_detected(self, log, tmp_path):
        """Removing an entry breaks the chain at the next entry."""
        for i in range(3):
            log.append(f"e{i}", "cap", "1.0", "hermes", "ok")

        lines = log.log_path.read_text().splitlines()
        # Remove middle entry
        lines = [lines[0], lines[2]]
        log.log_path.write_text("\n".join(lines) + "\n")

        ok, bad_idx = log.verify_chain()
        assert not ok
        assert bad_idx == 1

    def test_prepended_fake_entry_detected(self, log):
        """Inserting a fabricated first entry shifts hashes and breaks chain."""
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
        import hashlib, json
        body = {k: v for k, v in fake.items()}
        fake["entry_hash"] = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

        lines = [json.dumps(fake)] + lines
        log.log_path.write_text("\n".join(lines) + "\n")

        ok, bad_idx = log.verify_chain()
        assert not ok
        assert bad_idx == 1   # real first entry now has wrong prev_hash
