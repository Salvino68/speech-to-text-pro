"""Tests for ApprovalGate HMAC token creation and verification."""

import pytest

from hermes_cap.approval.gate import ApprovalGate
from hermes_cap.registry.schema import (
    CapabilityDefinition,
    CapabilityStatus,
    PermissionSet,
    ResourceLimits,
    BwrapPolicy,
    ImplementationRef,
)


def _make_cap(status=CapabilityStatus.ACTIVE) -> CapabilityDefinition:
    return CapabilityDefinition(
        id="test.ocr",
        name="OCR Tool",
        version="1.0.0",
        description="Runs tesseract OCR in sandbox",
        status=status,
        side_effects=["ocr_image_to_text"],
        permissions=PermissionSet(),
        resource_limits=ResourceLimits(timeout_seconds=30),
        bwrap_policy=BwrapPolicy(),
        implementation=ImplementationRef(
            kind="native_cli",
            module_or_command="tesseract",
            entrypoint="tesseract",
        ),
    )


@pytest.fixture
def gate():
    return ApprovalGate()


@pytest.fixture
def mc_key():
    return ApprovalGate.generate_mc_key()


class TestTokenLifecycle:
    def test_token_verifies_correctly(self, gate, mc_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key, notes="approved in DEV")
        assert gate.verify_token(
            record.approval_token, cap.id, cap.version, record.approved_at, mc_key
        )

    def test_wrong_key_fails_verification(self, gate, mc_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        wrong_key = ApprovalGate.generate_mc_key()
        assert not gate.verify_token(
            record.approval_token, cap.id, cap.version, record.approved_at, wrong_key
        )

    def test_modified_cap_id_fails(self, gate, mc_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        assert not gate.verify_token(
            record.approval_token, "tampered.id", cap.version, record.approved_at, mc_key
        )

    def test_modified_version_fails(self, gate, mc_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        assert not gate.verify_token(
            record.approval_token, cap.id, "9.9.9", record.approved_at, mc_key
        )

    def test_modified_timestamp_fails(self, gate, mc_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        assert not gate.verify_token(
            record.approval_token, cap.id, cap.version, "2000-01-01T00:00:00Z", mc_key
        )

    def test_forged_token_fails(self, gate, mc_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        assert not gate.verify_token(
            "deadbeef" * 8, cap.id, cap.version, record.approved_at, mc_key
        )


class TestCanExecute:
    def test_active_cap_with_valid_token_ok(self, gate, mc_key):
        cap = _make_cap(status=CapabilityStatus.ACTIVE)
        cap.approval = gate.create_approval_record(cap, mc_key)
        ok, msg = gate.can_execute(cap, mc_key)
        assert ok
        assert msg == "ok"

    def test_draft_cap_blocked(self, gate, mc_key):
        cap = _make_cap(status=CapabilityStatus.DRAFT)
        ok, msg = gate.can_execute(cap, mc_key)
        assert not ok
        assert "draft" in msg

    def test_pending_review_blocked(self, gate, mc_key):
        cap = _make_cap(status=CapabilityStatus.PENDING_REVIEW)
        ok, msg = gate.can_execute(cap, mc_key)
        assert not ok
        assert "pending_review" in msg

    def test_approved_but_not_active_blocked(self, gate, mc_key):
        cap = _make_cap(status=CapabilityStatus.APPROVED)
        ok, msg = gate.can_execute(cap, mc_key)
        assert not ok
        assert "approved" in msg

    def test_deactivated_cap_blocked(self, gate, mc_key):
        cap = _make_cap(status=CapabilityStatus.DEACTIVATED)
        ok, msg = gate.can_execute(cap, mc_key)
        assert not ok
        assert "deactivated" in msg

    def test_revoked_cap_blocked(self, gate, mc_key):
        cap = _make_cap(status=CapabilityStatus.REVOKED)
        ok, msg = gate.can_execute(cap, mc_key)
        assert not ok
        assert "revoked" in msg

    def test_active_no_approval_record_blocked(self, gate, mc_key):
        cap = _make_cap(status=CapabilityStatus.ACTIVE)
        # approval is None by default
        ok, msg = gate.can_execute(cap, mc_key)
        assert not ok
        assert "no approval record" in msg

    def test_active_empty_token_blocked(self, gate, mc_key):
        from hermes_cap.registry.schema import ApprovalRecord
        cap = _make_cap(status=CapabilityStatus.ACTIVE)
        cap.approval = ApprovalRecord(approved_at="2026-01-01T00:00:00Z", approval_token="")
        ok, msg = gate.can_execute(cap, mc_key)
        assert not ok
        assert "approval_token is empty" in msg

    def test_active_invalid_token_blocked(self, gate, mc_key):
        from hermes_cap.registry.schema import ApprovalRecord
        cap = _make_cap(status=CapabilityStatus.ACTIVE)
        cap.approval = ApprovalRecord(
            approved_at="2026-01-01T00:00:00Z",
            approval_token="this-is-forged",
        )
        ok, msg = gate.can_execute(cap, mc_key)
        assert not ok
        assert "HMAC verification failed" in msg


class TestManifest:
    def test_manifest_hash_deterministic(self, gate):
        cap = _make_cap()
        h1 = gate.manifest_hash(cap)
        h2 = gate.manifest_hash(cap)
        assert h1 == h2
        assert len(h1) == 64

    def test_manifest_hash_changes_on_description_change(self, gate):
        cap = _make_cap()
        h1 = gate.manifest_hash(cap)
        cap.description = "Changed description"
        h2 = gate.manifest_hash(cap)
        assert h1 != h2

    def test_generate_manifest_contains_key_fields(self, gate):
        cap = _make_cap()
        m = gate.generate_manifest(cap)
        assert m["cap_id"] == cap.id
        assert m["version"] == cap.version
        assert m["permissions"]["network"] is False
        assert m["bwrap_policy"]["unshare_net"] is True
