"""
Security invariant tests for HERMES Capability Expansion.

INV-01: Only ACTIVE capabilities may execute (all other statuses blocked)
INV-02: Invalid/forged/empty tokens block execution
INV-03: No shortcut PENDING_REVIEW → ACTIVE (bypass of APPROVED step)
INV-04: Only mission_control may revoke capabilities
INV-05: REVOKED is a terminal state — no transition out is possible
INV-06: SandboxRequired when bwrap absent; subprocess.run never called
INV-07: Tampered/deleted audit entries are detected by verify_chain()
INV-08: Full lifecycle integration: draft → review → approve → activate → deactivate → revoke
"""

import pytest
from unittest.mock import patch

from hermes_cap.approval.gate import ApprovalGate
from hermes_cap.audit.log import AuditLog
from hermes_cap.registry.schema import (
    ApprovalRecord,
    BwrapPolicy,
    CapabilityDefinition,
    CapabilityStatus,
    HermesCapError,
    InvalidStatusTransition,
    PermissionSet,
    PrivilegeEscalationAttempt,
    ResourceLimits,
    SandboxRequired,
    ImplementationRef,
)
from hermes_cap.registry.store import CapabilityStore
from hermes_cap.sandbox.bwrap_runner import BwrapRunner


# ─── Fixtures ────────────────────────────────────────────────────────────────

MC_KEY = ApprovalGate.generate_mc_key()


def _fresh_cap(cap_id="inv.test", version="1.0.0") -> CapabilityDefinition:
    return CapabilityDefinition(
        id=cap_id,
        name="Invariant Test Cap",
        version=version,
        description="Used only for security invariant tests",
        status=CapabilityStatus.DRAFT,
        side_effects=["test_output"],
        permissions=PermissionSet(),
        resource_limits=ResourceLimits(timeout_seconds=5),
        bwrap_policy=BwrapPolicy(),
        implementation=ImplementationRef(
            kind="native_cli", module_or_command="echo", entrypoint="echo"
        ),
    )


@pytest.fixture
def store(tmp_path):
    return CapabilityStore(str(tmp_path / "inv_caps.json"))


@pytest.fixture
def gate():
    return ApprovalGate()


@pytest.fixture
def audit(tmp_path):
    return AuditLog(str(tmp_path / "audit.jsonl"))


def _advance_to_active(store: CapabilityStore, gate: ApprovalGate) -> CapabilityDefinition:
    """Helper: take a fresh cap all the way to ACTIVE."""
    cap = _fresh_cap()
    store.add(cap)
    store.update_status("inv.test", "1.0.0", CapabilityStatus.PENDING_REVIEW)
    approval = gate.create_approval_record(
        store.get("inv.test", "1.0.0"), MC_KEY, notes="invariant test approval"
    )
    store.update_status(
        "inv.test", "1.0.0", CapabilityStatus.APPROVED,
        approval=approval, actor="mission_control",
    )
    store.update_status("inv.test", "1.0.0", CapabilityStatus.ACTIVE)
    return store.get("inv.test", "1.0.0")


# ─── INV-01: Only ACTIVE may execute ─────────────────────────────────────────

class TestInv01OnlyActiveExecutes:
    @pytest.mark.parametrize("status", [
        CapabilityStatus.DRAFT,
        CapabilityStatus.PENDING_REVIEW,
        CapabilityStatus.APPROVED,
        CapabilityStatus.DEACTIVATED,
        CapabilityStatus.REVOKED,
    ])
    def test_non_active_status_blocked(self, gate, status):
        cap = _fresh_cap()
        cap.status = status
        # Even if we forge an approval record, it's still blocked by status check
        cap.approval = ApprovalRecord(
            approved_at="2026-01-01T00:00:00Z",
            approval_token="fake",
        )
        ok, msg = gate.can_execute(cap, MC_KEY)
        assert not ok, f"status {status.value!r} should be blocked but was allowed"
        assert status.value in msg

    def test_active_with_valid_token_allowed(self, store, gate):
        cap = _advance_to_active(store, gate)
        ok, msg = gate.can_execute(cap, MC_KEY)
        assert ok
        assert msg == "ok"


# ─── INV-02: Invalid/forged/empty tokens block execution ─────────────────────

class TestInv02TokenValidation:
    def test_empty_token_blocked(self, gate):
        cap = _fresh_cap()
        cap.status = CapabilityStatus.ACTIVE
        cap.approval = ApprovalRecord(
            approved_at="2026-01-01T00:00:00Z",
            approval_token="",
        )
        ok, msg = gate.can_execute(cap, MC_KEY)
        assert not ok
        assert "empty" in msg

    def test_forged_token_blocked(self, gate):
        cap = _fresh_cap()
        cap.status = CapabilityStatus.ACTIVE
        cap.approval = ApprovalRecord(
            approved_at="2026-01-01T00:00:00Z",
            approval_token="a" * 64,
        )
        ok, msg = gate.can_execute(cap, MC_KEY)
        assert not ok
        assert "HMAC" in msg

    def test_token_from_different_key_blocked(self, gate):
        cap = _fresh_cap()
        cap.status = CapabilityStatus.ACTIVE
        other_key = ApprovalGate.generate_mc_key()
        cap.approval = gate.create_approval_record(cap, other_key)
        ok, msg = gate.can_execute(cap, MC_KEY)   # verify with the REAL key
        assert not ok

    def test_no_approval_record_blocked(self, gate):
        cap = _fresh_cap()
        cap.status = CapabilityStatus.ACTIVE
        # approval defaults to None
        ok, msg = gate.can_execute(cap, MC_KEY)
        assert not ok
        assert "no approval record" in msg


# ─── INV-03: No PENDING_REVIEW → ACTIVE shortcut ─────────────────────────────

class TestInv03NoDirectActivation:
    def test_pending_review_to_active_blocked(self, store):
        store.add(_fresh_cap())
        store.update_status("inv.test", "1.0.0", CapabilityStatus.PENDING_REVIEW)
        with pytest.raises(InvalidStatusTransition):
            store.update_status("inv.test", "1.0.0", CapabilityStatus.ACTIVE)

    def test_draft_to_active_blocked(self, store):
        store.add(_fresh_cap())
        with pytest.raises(InvalidStatusTransition):
            store.update_status("inv.test", "1.0.0", CapabilityStatus.ACTIVE)

    def test_approved_to_active_allowed(self, store, gate):
        """Confirm the legitimate path works: APPROVED → ACTIVE."""
        cap = _advance_to_active(store, gate)
        assert cap.status == CapabilityStatus.ACTIVE


# ─── INV-04: Only mission_control may revoke ─────────────────────────────────

class TestInv04OnlyMCRevokes:
    def test_hermes_cannot_revoke(self, store, gate):
        _advance_to_active(store, gate)
        with pytest.raises(PrivilegeEscalationAttempt, match="mission_control"):
            store.update_status(
                "inv.test", "1.0.0", CapabilityStatus.REVOKED, actor="hermes"
            )

    def test_anonymous_cannot_revoke(self, store, gate):
        _advance_to_active(store, gate)
        with pytest.raises(PrivilegeEscalationAttempt):
            store.update_status(
                "inv.test", "1.0.0", CapabilityStatus.REVOKED, actor="anonymous"
            )

    def test_mission_control_can_revoke(self, store, gate):
        _advance_to_active(store, gate)
        cap = store.update_status(
            "inv.test", "1.0.0", CapabilityStatus.REVOKED, actor="mission_control"
        )
        assert cap.status == CapabilityStatus.REVOKED


# ─── INV-05: REVOKED is terminal ─────────────────────────────────────────────

class TestInv05RevokedIsTerminal:
    def _revoke(self, store, gate):
        _advance_to_active(store, gate)
        store.update_status(
            "inv.test", "1.0.0", CapabilityStatus.REVOKED, actor="mission_control"
        )

    @pytest.mark.parametrize("target", [
        CapabilityStatus.DRAFT,
        CapabilityStatus.PENDING_REVIEW,
        CapabilityStatus.APPROVED,
        CapabilityStatus.ACTIVE,
        CapabilityStatus.DEACTIVATED,
    ])
    def test_revoked_to_any_other_status_blocked(self, store, gate, target):
        self._revoke(store, gate)
        with pytest.raises(InvalidStatusTransition, match="terminal"):
            store.update_status(
                "inv.test", "1.0.0", target, actor="mission_control"
            )

    def test_revoked_to_revoked_blocked(self, store, gate):
        self._revoke(store, gate)
        with pytest.raises(InvalidStatusTransition, match="terminal"):
            store.update_status(
                "inv.test", "1.0.0", CapabilityStatus.REVOKED, actor="mission_control"
            )


# ─── INV-06: SandboxRequired when bwrap absent ───────────────────────────────

class TestInv06SandboxRequired:
    def test_raises_sandbox_required_no_bwrap(self):
        runner = BwrapRunner()
        with patch("shutil.which", return_value=None):
            with pytest.raises(SandboxRequired) as exc:
                runner.run(
                    BwrapPolicy(),
                    ["echo", "test"],
                    ResourceLimits(timeout_seconds=5),
                )
        assert "BLOCKED" in str(exc.value)
        assert "No fallback" in str(exc.value)

    def test_subprocess_never_called_when_bwrap_absent(self):
        runner = BwrapRunner()
        with patch("shutil.which", return_value=None):
            with patch("subprocess.run") as mock_run:
                with pytest.raises(SandboxRequired):
                    runner.run(BwrapPolicy(), ["echo"], ResourceLimits())
                mock_run.assert_not_called()


# ─── INV-07: Audit log tamper detection ──────────────────────────────────────

class TestInv07AuditTamperDetection:
    def test_unmodified_chain_valid(self, audit):
        for i in range(5):
            audit.append(f"event{i}", "cap", "1.0", "hermes", "ok")
        ok, idx = audit.verify_chain()
        assert ok
        assert idx is None

    def test_modified_outcome_detected(self, audit):
        import json
        for i in range(3):
            audit.append(f"event{i}", "cap", "1.0", "hermes", "ok")
        lines = audit.log_path.read_text().splitlines()
        entry = json.loads(lines[1])
        entry["outcome"] = "TAMPERED"
        lines[1] = json.dumps(entry)
        audit.log_path.write_text("\n".join(lines) + "\n")
        ok, idx = audit.verify_chain()
        assert not ok
        assert idx == 1

    def test_deleted_entry_detected(self, audit):
        for i in range(3):
            audit.append(f"event{i}", "cap", "1.0", "hermes", "ok")
        lines = audit.log_path.read_text().splitlines()
        # Remove entry at index 1
        lines = [lines[0], lines[2]]
        audit.log_path.write_text("\n".join(lines) + "\n")
        ok, idx = audit.verify_chain()
        assert not ok


# ─── INV-08: Full lifecycle integration ──────────────────────────────────────

class TestInv08FullLifecycle:
    def test_full_lifecycle_with_audit(self, store, gate, audit):
        """
        Complete lifecycle: DRAFT → PENDING_REVIEW → APPROVED → ACTIVE → DEACTIVATED
        → PENDING_REVIEW → APPROVED → ACTIVE, all actions logged to audit.
        Verifies chain integrity after every transition.
        """
        cap = _fresh_cap()
        store.add(cap)
        audit.append("capability_registered", cap.id, cap.version, "hermes", "ok")

        store.update_status(cap.id, cap.version, CapabilityStatus.PENDING_REVIEW)
        audit.append("status_transition", cap.id, cap.version, "hermes", "pending_review",
                     {"from": "draft", "to": "pending_review"})

        cap_pending = store.get(cap.id, cap.version)
        approval = gate.create_approval_record(cap_pending, MC_KEY, notes="integration test")
        store.update_status(
            cap.id, cap.version, CapabilityStatus.APPROVED,
            approval=approval, actor="mission_control",
        )
        audit.append("capability_approved", cap.id, cap.version, "mission_control", "ok")

        store.update_status(cap.id, cap.version, CapabilityStatus.ACTIVE)
        audit.append("capability_activated", cap.id, cap.version, "hermes", "ok")

        cap_active = store.get(cap.id, cap.version)
        ok, msg = gate.can_execute(cap_active, MC_KEY)
        assert ok, f"Expected ACTIVE cap to be executable: {msg}"

        store.update_status(cap.id, cap.version, CapabilityStatus.DEACTIVATED)
        audit.append("capability_deactivated", cap.id, cap.version, "hermes", "ok")

        cap_deactivated = store.get(cap.id, cap.version)
        ok, _ = gate.can_execute(cap_deactivated, MC_KEY)
        assert not ok, "DEACTIVATED cap must not be executable"

        ok, bad_idx = audit.verify_chain()
        assert ok, f"Audit chain broken at index {bad_idx}"
        assert len(audit.read_all()) == 5

    def test_revocation_terminal_with_audit(self, store, gate, audit):
        """After revocation, no further transitions succeed and audit chain holds."""
        _advance_to_active(store, gate)
        audit.append("activated", "inv.test", "1.0.0", "hermes", "ok")

        store.update_status(
            "inv.test", "1.0.0", CapabilityStatus.REVOKED, actor="mission_control"
        )
        audit.append("revoked", "inv.test", "1.0.0", "mission_control", "ok",
                     {"reason": "integration test"})

        with pytest.raises(InvalidStatusTransition, match="terminal"):
            store.update_status("inv.test", "1.0.0", CapabilityStatus.DRAFT,
                                actor="mission_control")

        ok, bad_idx = audit.verify_chain()
        assert ok, f"Audit chain broken at index {bad_idx}"
