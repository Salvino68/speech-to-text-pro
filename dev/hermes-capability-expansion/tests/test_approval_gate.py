"""
Tests for ApprovalGate — Ed25519 asymmetric approval signatures (F-01).

Key changes from HMAC:
  - MC holds private key (32 bytes); HERMES holds only public key
  - can_execute() now takes public_key_bytes, not private mc_key
  - verify_signature() replaces verify_token()
  - Legacy HMAC tokens are explicitly rejected
  - Manifest hash drift is detected and blocks execution
"""

import pytest

from hermes_cap.approval.gate import ApprovalGate
from hermes_cap.registry.schema import (
    ApprovalRecord,
    BwrapPolicy,
    CapabilityDefinition,
    CapabilityStatus,
    ImplementationRef,
    PermissionSet,
    ResourceLimits,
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


@pytest.fixture
def pub_key(mc_key):
    return ApprovalGate.get_public_key_bytes(mc_key)


# ── Key generation and derivation ──────────────────────────────────────────────

class TestKeyGeneration:
    def test_mc_key_is_32_bytes(self):
        key = ApprovalGate.generate_mc_key()
        assert len(key) == 32
        assert isinstance(key, bytes)

    def test_different_mc_keys_are_unique(self):
        k1 = ApprovalGate.generate_mc_key()
        k2 = ApprovalGate.generate_mc_key()
        assert k1 != k2

    def test_public_key_derived_from_private(self, mc_key):
        pub = ApprovalGate.get_public_key_bytes(mc_key)
        assert len(pub) == 32
        assert isinstance(pub, bytes)

    def test_public_key_differs_from_private_key(self, mc_key, pub_key):
        assert mc_key != pub_key

    def test_same_private_key_always_gives_same_public_key(self, mc_key):
        pub1 = ApprovalGate.get_public_key_bytes(mc_key)
        pub2 = ApprovalGate.get_public_key_bytes(mc_key)
        assert pub1 == pub2


# ── Signature lifecycle ────────────────────────────────────────────────────────

class TestSignatureLifecycle:
    def test_signature_verifies_correctly(self, gate, mc_key, pub_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key, notes="approved in DEV")
        assert gate.verify_signature(
            record.approval_token,
            cap.id, cap.version,
            record.approved_at,
            record.manifest_hash,
            pub_key,
        )

    def test_wrong_public_key_fails_verification(self, gate, mc_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        wrong_key = ApprovalGate.generate_mc_key()
        wrong_pub = ApprovalGate.get_public_key_bytes(wrong_key)
        assert not gate.verify_signature(
            record.approval_token,
            cap.id, cap.version,
            record.approved_at,
            record.manifest_hash,
            wrong_pub,
        )

    def test_modified_cap_id_fails(self, gate, mc_key, pub_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        assert not gate.verify_signature(
            record.approval_token, "tampered.id", cap.version,
            record.approved_at, record.manifest_hash, pub_key,
        )

    def test_modified_version_fails(self, gate, mc_key, pub_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        assert not gate.verify_signature(
            record.approval_token, cap.id, "9.9.9",
            record.approved_at, record.manifest_hash, pub_key,
        )

    def test_modified_timestamp_fails(self, gate, mc_key, pub_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        assert not gate.verify_signature(
            record.approval_token, cap.id, cap.version,
            "2000-01-01T00:00:00Z", record.manifest_hash, pub_key,
        )

    def test_modified_manifest_hash_fails(self, gate, mc_key, pub_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        assert not gate.verify_signature(
            record.approval_token, cap.id, cap.version,
            record.approved_at, "0" * 64, pub_key,
        )

    def test_forged_token_fails(self, gate, mc_key, pub_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        assert not gate.verify_signature(
            "deadbeef" * 16, cap.id, cap.version,
            record.approved_at, record.manifest_hash, pub_key,
        )

    def test_signature_token_is_128_hex_chars(self, gate, mc_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        assert len(record.approval_token) == 128
        assert all(c in "0123456789abcdef" for c in record.approval_token)

    def test_signature_algorithm_is_ed25519(self, gate, mc_key):
        cap = _make_cap()
        record = gate.create_approval_record(cap, mc_key)
        assert record.signature_algorithm == "ed25519"


# ── can_execute — requires PUBLIC key ─────────────────────────────────────────

class TestCanExecute:
    def test_active_cap_with_valid_signature_ok(self, gate, mc_key, pub_key):
        cap = _make_cap(status=CapabilityStatus.ACTIVE)
        cap.approval = gate.create_approval_record(cap, mc_key)
        ok, msg = gate.can_execute(cap, pub_key)
        assert ok
        assert msg == "ok"

    def test_draft_cap_blocked(self, gate, pub_key):
        cap = _make_cap(status=CapabilityStatus.DRAFT)
        ok, msg = gate.can_execute(cap, pub_key)
        assert not ok
        assert "draft" in msg

    def test_pending_review_blocked(self, gate, pub_key):
        cap = _make_cap(status=CapabilityStatus.PENDING_REVIEW)
        ok, msg = gate.can_execute(cap, pub_key)
        assert not ok
        assert "pending_review" in msg

    def test_approved_but_not_active_blocked(self, gate, pub_key):
        cap = _make_cap(status=CapabilityStatus.APPROVED)
        ok, msg = gate.can_execute(cap, pub_key)
        assert not ok
        assert "approved" in msg

    def test_deactivated_cap_blocked(self, gate, pub_key):
        cap = _make_cap(status=CapabilityStatus.DEACTIVATED)
        ok, msg = gate.can_execute(cap, pub_key)
        assert not ok
        assert "deactivated" in msg

    def test_revoked_cap_blocked(self, gate, pub_key):
        cap = _make_cap(status=CapabilityStatus.REVOKED)
        ok, msg = gate.can_execute(cap, pub_key)
        assert not ok
        assert "revoked" in msg

    def test_active_no_approval_record_blocked(self, gate, pub_key):
        cap = _make_cap(status=CapabilityStatus.ACTIVE)
        ok, msg = gate.can_execute(cap, pub_key)
        assert not ok
        assert "no approval record" in msg

    def test_active_empty_token_blocked(self, gate, pub_key):
        cap = _make_cap(status=CapabilityStatus.ACTIVE)
        cap.approval = ApprovalRecord(approved_at="2026-01-01T00:00:00Z", approval_token="")
        ok, msg = gate.can_execute(cap, pub_key)
        assert not ok
        assert "approval_token is empty" in msg

    def test_active_invalid_signature_blocked(self, gate, pub_key):
        cap = _make_cap(status=CapabilityStatus.ACTIVE)
        gate2 = ApprovalGate()
        other_mc = ApprovalGate.generate_mc_key()
        cap.approval = gate2.create_approval_record(cap, other_mc)
        ok, msg = gate.can_execute(cap, pub_key)   # verify with REAL pub key
        assert not ok
        assert "signature" in msg.lower() or "failed" in msg.lower()

    def test_wrong_public_key_blocks_execution(self, gate, mc_key):
        cap = _make_cap(status=CapabilityStatus.ACTIVE)
        cap.approval = gate.create_approval_record(cap, mc_key)
        wrong_mc = ApprovalGate.generate_mc_key()
        wrong_pub = ApprovalGate.get_public_key_bytes(wrong_mc)
        ok, msg = gate.can_execute(cap, wrong_pub)
        assert not ok

    def test_legacy_hmac_algorithm_rejected(self, gate, mc_key, pub_key):
        """Legacy HMAC tokens must NOT be accepted by the Ed25519 gate."""
        cap = _make_cap(status=CapabilityStatus.ACTIVE)
        cap.approval = gate.create_approval_record(cap, mc_key)
        cap.approval.signature_algorithm = "hmac_sha256"  # simulate legacy token
        ok, msg = gate.can_execute(cap, pub_key)
        assert not ok
        assert "ed25519" in msg.lower() or "hmac" in msg.lower()

    def test_manifest_drift_blocks_execution(self, gate, mc_key, pub_key):
        """If the capability changes after approval, manifest_hash drifts → blocked."""
        cap = _make_cap(status=CapabilityStatus.ACTIVE)
        cap.approval = gate.create_approval_record(cap, mc_key)
        # Simulate: someone modifies the description after approval
        cap.description = "CHANGED DESCRIPTION — wider permissions now"
        ok, msg = gate.can_execute(cap, pub_key)
        assert not ok
        assert "manifest_hash" in msg or "changed" in msg.lower()


# ── Manifest ───────────────────────────────────────────────────────────────────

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

    def test_manifest_hash_changes_on_permission_change(self, gate):
        cap = _make_cap()
        h1 = gate.manifest_hash(cap)
        cap.permissions.network = True   # escalating permissions
        h2 = gate.manifest_hash(cap)
        assert h1 != h2

    def test_generate_manifest_contains_key_fields(self, gate):
        cap = _make_cap()
        m = gate.generate_manifest(cap)
        assert m["cap_id"] == cap.id
        assert m["version"] == cap.version
        assert m["permissions"]["network"] is False
        assert m["bwrap_policy"]["unshare_net"] is True

    def test_manifest_covers_resource_limits(self, gate):
        cap = _make_cap()
        m = gate.generate_manifest(cap)
        assert "timeout_seconds" in m["resource_limits"]
        assert "max_memory_mb" in m["resource_limits"]
