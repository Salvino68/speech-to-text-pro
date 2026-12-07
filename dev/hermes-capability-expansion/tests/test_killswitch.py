"""
Tests for the HERMES Capability Expansion kill switch (Point 7).

Verifies that the central deactivation mechanism:
  - Is off by default
  - Responds to HERMES_CAPABILITY_KILLSWITCH env var
  - Responds to the sentinel file
  - Blocks can_execute() when active
  - Returns a meaningful reason string
"""

import os
import shutil
from pathlib import Path

import pytest

from hermes_cap.approval.gate import ApprovalGate
from hermes_cap.killswitch import KillSwitch, is_capability_expansion_enabled
from hermes_cap.registry.schema import CapabilityStatus


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Ensure kill switch env var is unset for each test."""
    monkeypatch.delenv("HERMES_CAPABILITY_KILLSWITCH", raising=False)
    monkeypatch.delenv("HERMES_KILLSWITCH_FILE", raising=False)


# ── KillSwitch unit tests ─────────────────────────────────────────────────────

class TestKillSwitchDefault:
    def test_off_by_default(self):
        ks = KillSwitch()
        assert ks.is_active() is False

    def test_enabled_returns_true_empty(self):
        ok, reason = is_capability_expansion_enabled()
        assert ok is True
        assert reason == ""


class TestKillSwitchEnvVar:
    def test_env_var_1_activates(self, monkeypatch):
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "1")
        ks = KillSwitch()
        assert ks.is_active() is True

    def test_env_var_true_activates(self, monkeypatch):
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "true")
        ks = KillSwitch()
        assert ks.is_active() is True

    def test_env_var_yes_activates(self, monkeypatch):
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "yes")
        ks = KillSwitch()
        assert ks.is_active() is True

    def test_env_var_0_does_not_activate(self, monkeypatch):
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "0")
        ks = KillSwitch()
        assert ks.is_active() is False

    def test_env_var_reason_mentions_env(self, monkeypatch):
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "1")
        ks = KillSwitch()
        assert "HERMES_CAPABILITY_KILLSWITCH" in ks.reason()

    def test_function_returns_false_with_env_var(self, monkeypatch):
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "1")
        ok, reason = is_capability_expansion_enabled()
        assert ok is False
        assert reason != ""


class TestKillSwitchSentinelFile:
    def test_sentinel_file_activates(self, tmp_path, monkeypatch):
        sentinel = tmp_path / "hermes.disabled"
        sentinel.touch()
        monkeypatch.setenv("HERMES_KILLSWITCH_FILE", str(sentinel))
        ks = KillSwitch()
        assert ks.is_active() is True

    def test_missing_sentinel_does_not_activate(self, tmp_path, monkeypatch):
        sentinel = tmp_path / "hermes.disabled"
        monkeypatch.setenv("HERMES_KILLSWITCH_FILE", str(sentinel))
        ks = KillSwitch()
        assert ks.is_active() is False

    def test_activate_via_file(self, tmp_path, monkeypatch):
        sentinel = tmp_path / "hermes.disabled"
        monkeypatch.setenv("HERMES_KILLSWITCH_FILE", str(sentinel))
        ks = KillSwitch()
        assert ks.is_active() is False
        created = ks.activate_via_file()
        assert created.exists()
        assert ks.is_active() is True

    def test_deactivate_via_file(self, tmp_path, monkeypatch):
        sentinel = tmp_path / "hermes.disabled"
        sentinel.touch()
        monkeypatch.setenv("HERMES_KILLSWITCH_FILE", str(sentinel))
        ks = KillSwitch()
        assert ks.is_active() is True
        removed = ks.deactivate_via_file()
        assert removed is True
        assert ks.is_active() is False

    def test_deactivate_idempotent(self, tmp_path, monkeypatch):
        sentinel = tmp_path / "hermes.disabled"
        monkeypatch.setenv("HERMES_KILLSWITCH_FILE", str(sentinel))
        ks = KillSwitch()
        result = ks.deactivate_via_file()
        assert result is False   # file never existed


# ── ApprovalGate integration ──────────────────────────────────────────────────

class TestApprovalGateKillSwitch:
    """Verify kill switch is checked before cryptographic verification."""

    def _build_active_cap(self, tmp_path):
        from hermes_cap.capabilities.audio_speech_probe_definition import (
            get_capability_definition,
            CAPABILITY_ID,
            CAPABILITY_VERSION,
        )
        from hermes_cap.autonomy.developer import CapabilityStore

        store = CapabilityStore(str(tmp_path / "caps.json"))
        cap = get_capability_definition()
        store.add(cap)
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.PENDING_REVIEW)
        mc_key = ApprovalGate.generate_mc_key()
        gate = ApprovalGate()
        pending_cap = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        approval = gate.create_approval_record(pending_cap, mc_key)
        store.update_status(
            CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.APPROVED,
            approval=approval, actor="mission_control",
        )
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.ACTIVE)
        active_cap = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        mc_pub = ApprovalGate.get_public_key_bytes(mc_key)
        return active_cap, mc_pub

    def test_killswitch_blocks_valid_capability(self, tmp_path, monkeypatch):
        """Even a fully approved, active capability must be blocked when kill switch is on."""
        active_cap, mc_pub = self._build_active_cap(tmp_path)
        gate = ApprovalGate()

        # Confirm it passes without the kill switch
        ok, reason = gate.can_execute(active_cap, mc_pub)
        assert ok is True

        # Engage kill switch
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "1")
        ok, reason = gate.can_execute(active_cap, mc_pub)
        assert ok is False
        assert "disabled" in reason.lower()

    def test_killswitch_reason_in_response(self, tmp_path, monkeypatch):
        active_cap, mc_pub = self._build_active_cap(tmp_path)
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "1")
        gate = ApprovalGate()
        ok, reason = gate.can_execute(active_cap, mc_pub)
        assert ok is False
        assert "HERMES_CAPABILITY_KILLSWITCH" in reason
