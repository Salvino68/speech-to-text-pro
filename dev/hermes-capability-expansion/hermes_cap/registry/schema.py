from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, Optional


# ─── Status Machine ──────────────────────────────────────────────────────────

class CapabilityStatus(str, Enum):
    DRAFT = "draft"
    PENDING_REVIEW = "pending_review"
    APPROVED = "approved"
    ACTIVE = "active"
    DEACTIVATED = "deactivated"
    REVOKED = "revoked"   # terminal, MC only


# Allowed transitions: source → {allowed targets}
# REVOKED as target is handled separately (MC-only gate in store.py)
ALLOWED_TRANSITIONS: dict[CapabilityStatus, set[CapabilityStatus]] = {
    CapabilityStatus.DRAFT: {CapabilityStatus.PENDING_REVIEW},
    CapabilityStatus.PENDING_REVIEW: {CapabilityStatus.APPROVED, CapabilityStatus.DRAFT},
    CapabilityStatus.APPROVED: {CapabilityStatus.ACTIVE, CapabilityStatus.PENDING_REVIEW},
    CapabilityStatus.ACTIVE: {CapabilityStatus.DEACTIVATED},
    CapabilityStatus.DEACTIVATED: {CapabilityStatus.PENDING_REVIEW},
    CapabilityStatus.REVOKED: set(),   # terminal
}

# Transitions that require a valid MC approval token
APPROVAL_REQUIRED_TRANSITIONS: frozenset[tuple[CapabilityStatus, CapabilityStatus]] = frozenset({
    (CapabilityStatus.PENDING_REVIEW, CapabilityStatus.APPROVED),
})


# ─── Parameter Definitions ───────────────────────────────────────────────────

@dataclass
class PathConstraint:
    allowed_dirs: list[str] = field(default_factory=list)
    must_exist: bool = False
    must_be_file: bool = False
    must_be_dir: bool = False


@dataclass
class ParameterDef:
    name: str
    type: Literal["string", "integer", "float", "boolean", "path", "enum"]
    description: str
    required: bool = True
    default: Optional[Any] = None
    enum_values: Optional[list[str]] = None
    path_constraint: Optional[PathConstraint] = None
    max_length: Optional[int] = None
    min_value: Optional[float] = None
    max_value: Optional[float] = None


# ─── Permissions & Sandbox ───────────────────────────────────────────────────

@dataclass
class PermissionSet:
    file_read: list[str] = field(default_factory=list)   # glob patterns
    file_write: list[str] = field(default_factory=list)  # glob patterns
    network: bool = False                                  # always False in sandbox
    subprocess: bool = True                               # always through bwrap
    env_vars: list[str] = field(default_factory=list)    # allowed env var names


@dataclass
class ResourceLimits:
    timeout_seconds: int = 30
    max_memory_mb: int = 512
    max_output_bytes: int = 10_485_760   # 10 MB
    max_cpu_seconds: float = 20.0


@dataclass
class BwrapPolicy:
    bind_ro: list[str] = field(default_factory=list)   # read-only bind mounts
    bind_rw: list[str] = field(default_factory=list)   # read-write bind mounts
    unshare_net: bool = True
    unshare_pid: bool = True
    unshare_ipc: bool = True
    new_session: bool = True
    die_with_parent: bool = True


# ─── Implementation Reference ────────────────────────────────────────────────

@dataclass
class ImplementationRef:
    kind: Literal["mcp", "native_cli", "cli_anything_harness", "python_function"]
    module_or_command: str
    entrypoint: str
    harness_path: Optional[str] = None
    # SHA-256 of the implementing source file. When set it is part of the
    # approval manifest hash, so an approval is bound to the exact code.
    code_sha256: Optional[str] = None


# ─── Approval Record ─────────────────────────────────────────────────────────

@dataclass
class ApprovalRecord:
    approved_by: str = "mission_control"
    approved_at: str = ""
    approval_token: str = ""   # Ed25519 signature (128 hex chars) or legacy HMAC
    manifest_hash: str = ""
    notes: str = ""
    signature_algorithm: str = "ed25519"  # "ed25519" (default) or "hmac_sha256" (legacy)


# ─── Capability Definition ───────────────────────────────────────────────────

@dataclass
class CapabilityDefinition:
    id: str
    name: str
    version: str
    description: str
    status: CapabilityStatus = CapabilityStatus.DRAFT
    parameters: list[ParameterDef] = field(default_factory=list)
    side_effects: list[str] = field(default_factory=list)
    permissions: PermissionSet = field(default_factory=PermissionSet)
    resource_limits: ResourceLimits = field(default_factory=ResourceLimits)
    bwrap_policy: BwrapPolicy = field(default_factory=BwrapPolicy)
    implementation: Optional[ImplementationRef] = None
    created_at: str = ""
    updated_at: str = ""
    approval: Optional[ApprovalRecord] = None
    hermes_tool_schema: dict = field(default_factory=dict)

    def to_hermes_tool(self) -> dict:
        """Generate OpenAI/Anthropic-compatible tool definition for HERMES."""
        props: dict[str, Any] = {}
        required: list[str] = []
        for p in self.parameters:
            prop: dict[str, Any] = {"description": p.description}
            if p.type == "string":
                prop["type"] = "string"
                if p.max_length:
                    prop["maxLength"] = p.max_length
            elif p.type == "integer":
                prop["type"] = "integer"
                if p.min_value is not None:
                    prop["minimum"] = p.min_value
                if p.max_value is not None:
                    prop["maximum"] = p.max_value
            elif p.type == "float":
                prop["type"] = "number"
                if p.min_value is not None:
                    prop["minimum"] = p.min_value
                if p.max_value is not None:
                    prop["maximum"] = p.max_value
            elif p.type == "boolean":
                prop["type"] = "boolean"
            elif p.type == "path":
                prop["type"] = "string"
                if p.path_constraint and p.path_constraint.allowed_dirs:
                    prop["description"] += (
                        f" (must be in: {', '.join(p.path_constraint.allowed_dirs)})"
                    )
            elif p.type == "enum":
                prop["type"] = "string"
                if p.enum_values:
                    prop["enum"] = p.enum_values
            if p.default is not None:
                prop["default"] = p.default
            props[p.name] = prop
            if p.required:
                required.append(p.name)
        return {
            "name": self.id,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": required,
            },
        }


# ─── Exception Hierarchy ─────────────────────────────────────────────────────

class HermesCapError(Exception):
    pass

class CapabilityNotFound(HermesCapError):
    pass

class InvalidStatusTransition(HermesCapError):
    pass

class ApprovalRequired(HermesCapError):
    pass

class InvalidApprovalToken(HermesCapError):
    pass

class SandboxRequired(HermesCapError):
    pass

class AuditLogTampered(HermesCapError):
    pass

class PrivilegeEscalationAttempt(HermesCapError):
    pass


# ─── Serialization ───────────────────────────────────────────────────────────

def _convert(obj: Any) -> Any:
    if isinstance(obj, Enum):
        return obj.value
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: _convert(getattr(obj, k)) for k in obj.__dataclass_fields__}
    if isinstance(obj, list):
        return [_convert(i) for i in obj]
    if isinstance(obj, dict):
        return {k: _convert(v) for k, v in obj.items()}
    return obj


def cap_to_dict(cap: CapabilityDefinition) -> dict:
    return _convert(cap)


def cap_from_dict(d: dict) -> CapabilityDefinition:
    def _param(p: dict) -> ParameterDef:
        pc = p.get("path_constraint")
        return ParameterDef(
            name=p["name"],
            type=p["type"],
            description=p["description"],
            required=p.get("required", True),
            default=p.get("default"),
            enum_values=p.get("enum_values"),
            path_constraint=PathConstraint(**pc) if pc else None,
            max_length=p.get("max_length"),
            min_value=p.get("min_value"),
            max_value=p.get("max_value"),
        )

    def _perms(p: dict) -> PermissionSet:
        return PermissionSet(
            file_read=p.get("file_read", []),
            file_write=p.get("file_write", []),
            network=p.get("network", False),
            subprocess=p.get("subprocess", True),
            env_vars=p.get("env_vars", []),
        )

    def _limits(r: dict) -> ResourceLimits:
        return ResourceLimits(
            timeout_seconds=r.get("timeout_seconds", 30),
            max_memory_mb=r.get("max_memory_mb", 512),
            max_output_bytes=r.get("max_output_bytes", 10_485_760),
            max_cpu_seconds=r.get("max_cpu_seconds", 20.0),
        )

    def _bwrap(b: dict) -> BwrapPolicy:
        return BwrapPolicy(
            bind_ro=b.get("bind_ro", []),
            bind_rw=b.get("bind_rw", []),
            unshare_net=b.get("unshare_net", True),
            unshare_pid=b.get("unshare_pid", True),
            unshare_ipc=b.get("unshare_ipc", True),
            new_session=b.get("new_session", True),
            die_with_parent=b.get("die_with_parent", True),
        )

    def _impl(i: Optional[dict]) -> Optional[ImplementationRef]:
        if not i:
            return None
        return ImplementationRef(
            kind=i["kind"],
            module_or_command=i["module_or_command"],
            entrypoint=i["entrypoint"],
            harness_path=i.get("harness_path"),
            code_sha256=i.get("code_sha256"),
        )

    def _approval(a: Optional[dict]) -> Optional[ApprovalRecord]:
        if not a:
            return None
        return ApprovalRecord(
            approved_by=a.get("approved_by", "mission_control"),
            approved_at=a.get("approved_at", ""),
            approval_token=a.get("approval_token", ""),
            manifest_hash=a.get("manifest_hash", ""),
            notes=a.get("notes", ""),
            signature_algorithm=a.get("signature_algorithm", "ed25519"),
        )

    return CapabilityDefinition(
        id=d["id"],
        name=d["name"],
        version=d["version"],
        description=d["description"],
        status=CapabilityStatus(d.get("status", "draft")),
        parameters=[_param(p) for p in d.get("parameters", [])],
        side_effects=d.get("side_effects", []),
        permissions=_perms(d.get("permissions", {})),
        resource_limits=_limits(d.get("resource_limits", {})),
        bwrap_policy=_bwrap(d.get("bwrap_policy", {})),
        implementation=_impl(d.get("implementation")),
        created_at=d.get("created_at", ""),
        updated_at=d.get("updated_at", ""),
        approval=_approval(d.get("approval")),
        hermes_tool_schema=d.get("hermes_tool_schema", {}),
    )
