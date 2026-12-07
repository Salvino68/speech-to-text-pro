"""Tests for CapabilityStore and schema serialisation."""

import pytest
import tempfile
import os

from hermes_cap.registry.schema import (
    CapabilityDefinition,
    CapabilityStatus,
    ParameterDef,
    PermissionSet,
    ResourceLimits,
    BwrapPolicy,
    ImplementationRef,
    ApprovalRecord,
    cap_to_dict,
    cap_from_dict,
    InvalidStatusTransition,
    CapabilityNotFound,
    ApprovalRequired,
)
from hermes_cap.registry.store import CapabilityStore


def _make_cap(cap_id="test.echo", version="1.0.0") -> CapabilityDefinition:
    return CapabilityDefinition(
        id=cap_id,
        name="Echo Test",
        version=version,
        description="Echoes input for testing",
        status=CapabilityStatus.DRAFT,
        parameters=[
            ParameterDef(
                name="message",
                type="string",
                description="Message to echo",
                required=True,
                max_length=256,
            )
        ],
        side_effects=["stdout_write"],
        permissions=PermissionSet(file_read=[], file_write=[], network=False),
        resource_limits=ResourceLimits(timeout_seconds=5),
        bwrap_policy=BwrapPolicy(),
        implementation=ImplementationRef(
            kind="native_cli",
            module_or_command="echo",
            entrypoint="echo",
        ),
    )


@pytest.fixture
def store(tmp_path):
    return CapabilityStore(str(tmp_path / "caps.json"))


class TestCapabilityStore:
    def test_add_and_get(self, store):
        cap = _make_cap()
        store.add(cap)
        retrieved = store.get("test.echo", "1.0.0")
        assert retrieved.id == "test.echo"
        assert retrieved.status == CapabilityStatus.DRAFT

    def test_add_sets_timestamps(self, store):
        cap = _make_cap()
        store.add(cap)
        retrieved = store.get("test.echo")
        assert retrieved.created_at != ""
        assert retrieved.updated_at != ""

    def test_add_duplicate_raises(self, store):
        store.add(_make_cap())
        with pytest.raises(ValueError, match="already exists"):
            store.add(_make_cap())

    def test_add_non_draft_raises(self, store):
        cap = _make_cap()
        cap.status = CapabilityStatus.PENDING_REVIEW
        with pytest.raises(ValueError, match="DRAFT"):
            store.add(cap)

    def test_get_not_found_raises(self, store):
        with pytest.raises(CapabilityNotFound):
            store.get("does.not.exist")

    def test_get_wrong_version_raises(self, store):
        store.add(_make_cap())
        with pytest.raises(CapabilityNotFound):
            store.get("test.echo", "9.9.9")

    def test_list_all_empty(self, store):
        assert store.list_all() == []

    def test_list_all_returns_all(self, store):
        store.add(_make_cap("cap.a", "1.0.0"))
        store.add(_make_cap("cap.b", "1.0.0"))
        all_caps = store.list_all()
        assert len(all_caps) == 2

    def test_list_active_empty_when_all_draft(self, store):
        store.add(_make_cap())
        assert store.list_active() == []

    def test_atomic_write_no_partial_state(self, store, tmp_path):
        """Verify no .tmp file lingers after a successful write."""
        store.add(_make_cap())
        tmp_file = tmp_path / "caps.tmp"
        assert not tmp_file.exists()

    def test_status_transition_draft_to_pending(self, store):
        cap = _make_cap()
        store.add(cap)
        updated = store.update_status(
            "test.echo", "1.0.0", CapabilityStatus.PENDING_REVIEW, actor="hermes"
        )
        assert updated.status == CapabilityStatus.PENDING_REVIEW

    def test_pending_to_approved_requires_token(self, store):
        store.add(_make_cap())
        store.update_status("test.echo", "1.0.0", CapabilityStatus.PENDING_REVIEW)
        with pytest.raises(ApprovalRequired):
            store.update_status(
                "test.echo",
                "1.0.0",
                CapabilityStatus.APPROVED,
                approval=None,
            )

    def test_pending_to_approved_with_token(self, store):
        store.add(_make_cap())
        store.update_status("test.echo", "1.0.0", CapabilityStatus.PENDING_REVIEW)
        approval = ApprovalRecord(
            approved_by="mission_control",
            approved_at="2026-01-01T00:00:00Z",
            approval_token="fake-token-for-test",
        )
        updated = store.update_status(
            "test.echo",
            "1.0.0",
            CapabilityStatus.APPROVED,
            approval=approval,
            actor="mission_control",
        )
        assert updated.status == CapabilityStatus.APPROVED
        assert updated.approval is not None

    def test_invalid_transition_raises(self, store):
        store.add(_make_cap())
        with pytest.raises(InvalidStatusTransition):
            store.update_status("test.echo", "1.0.0", CapabilityStatus.ACTIVE)

    def test_save_updates_fields(self, store):
        store.add(_make_cap())
        cap = store.get("test.echo")
        cap.description = "Updated description"
        store.save(cap)
        retrieved = store.get("test.echo")
        assert retrieved.description == "Updated description"

    def test_save_nonexistent_raises(self, store):
        cap = _make_cap()
        cap.created_at = "2026-01-01T00:00:00Z"
        with pytest.raises(CapabilityNotFound):
            store.save(cap)


class TestSerialisationRoundtrip:
    def test_cap_to_dict_and_back(self):
        cap = _make_cap()
        d = cap_to_dict(cap)
        cap2 = cap_from_dict(d)
        assert cap2.id == cap.id
        assert cap2.version == cap.version
        assert cap2.status == cap.status
        assert cap2.parameters[0].name == "message"
        assert cap2.parameters[0].max_length == 256

    def test_enum_serialised_as_string(self):
        cap = _make_cap()
        d = cap_to_dict(cap)
        assert d["status"] == "draft"

    def test_to_hermes_tool_schema(self):
        cap = _make_cap()
        schema = cap.to_hermes_tool()
        assert schema["name"] == "test.echo"
        assert "message" in schema["parameters"]["properties"]
        assert "message" in schema["parameters"]["required"]
        assert schema["parameters"]["properties"]["message"]["maxLength"] == 256
