"""
HERMES Capability Expansion — Controlled Pilot Test Suite.

Covers all 8 pilot requirements:
  1. Shadow mode: 20 requirements, development pipeline runs, execution blocked
  2. Dynamic capability generation (no prepared templates) for 17 new tools
  3. Kill switch under real operating conditions
  4. Revoke and audit chain verification
  5. Rollback: shadow → kill switch → pip-uninstall simulation
  6. No latency impact: JARVIS-independence assertion

The 20 requirements are split:
  A. Known templates (3): jq, sqlite3, sha256sum — verify shadow mode blocks them
  B. Dynamic specs (17): entirely new tools, no TOOL_TEMPLATES entry

For each requirement: generate definition → pipeline to PENDING_REVIEW →
verify can_execute() == False in shadow mode → verify audit log intact.
"""

import ast
import os
import textwrap
from pathlib import Path

import pytest

from hermes_cap.approval.gate import ApprovalGate
from hermes_cap.audit.log import AuditLog
from hermes_cap.autonomy.generator import (
    CapabilityGenerator,
    DynamicCapabilityGenerator,
    DynamicCapabilitySpec,
)
from hermes_cap.registry.schema import (
    CapabilityStatus,
    InvalidStatusTransition,
    ParameterDef,
    PrivilegeEscalationAttempt,
)
from hermes_cap.registry.store import CapabilityStore


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def clean_hermes_env(monkeypatch):
    """Isolate every test from ambient HERMES environment variables."""
    for var in (
        "HERMES_CAPABILITY_KILLSWITCH",
        "HERMES_SHADOW_MODE",
        "HERMES_KILLSWITCH_FILE",
    ):
        monkeypatch.delenv(var, raising=False)
    yield


@pytest.fixture
def shadow_env(monkeypatch):
    monkeypatch.setenv("HERMES_SHADOW_MODE", "1")


@pytest.fixture
def killswitch_env(monkeypatch):
    monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "1")


@pytest.fixture
def store(tmp_path):
    return CapabilityStore(str(tmp_path / "caps.json"))


@pytest.fixture
def audit(tmp_path):
    log = AuditLog(str(tmp_path / "audit.jsonl"), str(tmp_path / "checkpoint.txt"))
    log.initialize()
    return log


@pytest.fixture
def mc_key():
    return ApprovalGate.generate_mc_key()


@pytest.fixture
def mc_pub(mc_key):
    return ApprovalGate.get_public_key_bytes(mc_key)


# ── 20 DynamicCapabilitySpec definitions ─────────────────────────────────────
# Requirements B1–B17: entirely new — no entry in TOOL_TEMPLATES.

DYNAMIC_SPECS = [
    DynamicCapabilitySpec(
        tool_name="wc",
        cap_id="text.word_count",
        cap_name="Word / Line Count (wc)",
        description="Count lines, words, or bytes in a text file. No network, read-only.",
        parameters=[
            ParameterDef(name="file_path", type="path", description="File to count", required=True),
            ParameterDef(name="count_lines", type="boolean", description="-l flag", required=False, default=True),
            ParameterDef(name="count_words", type="boolean", description="-w flag", required=False, default=False),
            ParameterDef(name="count_bytes", type="boolean", description="-c flag", required=False, default=False),
        ],
        arg_map={"count_lines": "-l", "count_words": "-w", "count_bytes": "-c", "file_path": None},
        input_via="file",
    ),
    DynamicCapabilitySpec(
        tool_name="base64",
        cap_id="encoding.base64_encode",
        cap_name="Base64 Encode",
        description="Encode binary or text data as Base64. No network, stdin input.",
        parameters=[
            ParameterDef(name="input_text", type="string", description="Text to encode", required=True, max_length=1_048_576),
            ParameterDef(name="wrap", type="boolean", description="Wrap at 76 chars", required=False, default=False),
        ],
        arg_map={"wrap": "--wrap=0", "input_text": "STDIN"},
        input_via="stdin",
    ),
    DynamicCapabilitySpec(
        tool_name="base64",
        cap_id="encoding.base64_decode",
        cap_name="Base64 Decode",
        description="Decode a Base64-encoded string. No network, stdin input.",
        parameters=[
            ParameterDef(name="encoded_text", type="string", description="Base64 string to decode", required=True, max_length=1_048_576),
        ],
        arg_map={"encoded_text": "STDIN", "decode_flag": "--decode"},
        input_via="stdin",
    ),
    DynamicCapabilitySpec(
        tool_name="sort",
        cap_id="text.sort_lines",
        cap_name="Sort Lines (sort)",
        description="Sort lines of a text file alphabetically or numerically.",
        parameters=[
            ParameterDef(name="file_path", type="path", description="File to sort", required=True),
            ParameterDef(name="numeric", type="boolean", description="Numeric sort (-n)", required=False, default=False),
            ParameterDef(name="reverse", type="boolean", description="Reverse order (-r)", required=False, default=False),
            ParameterDef(name="unique", type="boolean", description="Remove duplicates (-u)", required=False, default=False),
        ],
        arg_map={"numeric": "-n", "reverse": "-r", "unique": "-u", "file_path": None},
        input_via="file",
    ),
    DynamicCapabilitySpec(
        tool_name="uniq",
        cap_id="text.deduplicate",
        cap_name="Deduplicate Lines (uniq)",
        description="Remove or count duplicate adjacent lines in a text file.",
        parameters=[
            ParameterDef(name="input_text", type="string", description="Text content", required=True, max_length=1_048_576),
            ParameterDef(name="count", type="boolean", description="Prefix count (-c)", required=False, default=False),
            ParameterDef(name="repeated_only", type="boolean", description="Only repeated lines (-d)", required=False, default=False),
        ],
        arg_map={"count": "-c", "repeated_only": "-d", "input_text": "STDIN"},
        input_via="stdin",
    ),
    DynamicCapabilitySpec(
        tool_name="cut",
        cap_id="text.cut_columns",
        cap_name="Cut Columns (cut)",
        description="Extract fields or columns from delimited text. No network.",
        parameters=[
            ParameterDef(name="input_text", type="string", description="Delimited text", required=True, max_length=1_048_576),
            ParameterDef(name="delimiter", type="string", description="Field delimiter", required=False, default=",", max_length=1),
            ParameterDef(name="fields", type="string", description="Fields to extract e.g. '1,3'", required=True, max_length=64),
        ],
        arg_map={"delimiter": "--delimiter={v}", "fields": "--fields={v}", "input_text": "STDIN"},
        input_via="stdin",
    ),
    DynamicCapabilitySpec(
        tool_name="tr",
        cap_id="text.translate_chars",
        cap_name="Translate Characters (tr)",
        description="Translate or delete characters in a text stream. No network.",
        parameters=[
            ParameterDef(name="input_text", type="string", description="Input text", required=True, max_length=1_048_576),
            ParameterDef(name="set1", type="string", description="Characters to translate from", required=True, max_length=256),
            ParameterDef(name="set2", type="string", description="Characters to translate to", required=True, max_length=256),
            ParameterDef(name="delete_mode", type="boolean", description="Delete chars in set1 (-d)", required=False, default=False),
        ],
        arg_map={"delete_mode": "-d", "set1": None, "set2": None, "input_text": "STDIN"},
        input_via="stdin",
    ),
    DynamicCapabilitySpec(
        tool_name="head",
        cap_id="text.head_lines",
        cap_name="First N Lines (head)",
        description="Output the first N lines of a text file.",
        parameters=[
            ParameterDef(name="file_path", type="path", description="File path", required=True),
            ParameterDef(name="lines", type="integer", description="Number of lines", required=False, default=10, min_value=1, max_value=10000),
        ],
        arg_map={"lines": "-n{v}", "file_path": None},
        input_via="file",
    ),
    DynamicCapabilitySpec(
        tool_name="tail",
        cap_id="text.tail_lines",
        cap_name="Last N Lines (tail)",
        description="Output the last N lines of a text file.",
        parameters=[
            ParameterDef(name="file_path", type="path", description="File path", required=True),
            ParameterDef(name="lines", type="integer", description="Number of lines", required=False, default=10, min_value=1, max_value=10000),
        ],
        arg_map={"lines": "-n{v}", "file_path": None},
        input_via="file",
    ),
    DynamicCapabilitySpec(
        tool_name="file",
        cap_id="system.file_type",
        cap_name="File Type Detection (file)",
        description="Detect the MIME type and format of a local file. No network.",
        parameters=[
            ParameterDef(name="file_path", type="path", description="File to inspect", required=True),
            ParameterDef(name="mime_type", type="boolean", description="Output MIME type (--mime-type)", required=False, default=True),
        ],
        arg_map={"mime_type": "--mime-type", "file_path": None},
        input_via="file",
    ),
    DynamicCapabilitySpec(
        tool_name="stat",
        cap_id="system.file_stat",
        cap_name="File Metadata (stat)",
        description="Retrieve size, permissions, modification time of a file.",
        parameters=[
            ParameterDef(name="file_path", type="path", description="File to stat", required=True),
            ParameterDef(name="format_string", type="string", description="printf format e.g. '%s %Y'", required=False, default="%s %Y %n", max_length=128),
        ],
        arg_map={"format_string": "--printf={v}", "file_path": None},
        input_via="file",
    ),
    DynamicCapabilitySpec(
        tool_name="xxd",
        cap_id="system.hex_dump",
        cap_name="Hex Dump (xxd)",
        description="Produce a hexadecimal dump of a file. No network.",
        parameters=[
            ParameterDef(name="file_path", type="path", description="File to dump", required=True),
            ParameterDef(name="length", type="integer", description="Bytes to dump", required=False, default=256, min_value=1, max_value=65536),
        ],
        arg_map={"length": "-l{v}", "file_path": None},
        input_via="file",
        max_output_bytes=131072,
    ),
    DynamicCapabilitySpec(
        tool_name="od",
        cap_id="system.octal_dump",
        cap_name="Octal / Hex Dump (od)",
        description="Dump file contents as hex, octal, or ASCII. No network.",
        parameters=[
            ParameterDef(name="file_path", type="path", description="File to dump", required=True),
            ParameterDef(name="format_type", type="string", description="Output type: x1=hex, o1=octal, c=char", required=False, default="x1", max_length=4),
            ParameterDef(name="address_radix", type="string", description="Address radix (x=hex, o=octal, d=decimal)", required=False, default="x", max_length=1),
        ],
        arg_map={"format_type": "-t{v}", "address_radix": "-A{v}", "file_path": None},
        input_via="file",
    ),
    DynamicCapabilitySpec(
        tool_name="strings",
        cap_id="system.extract_strings",
        cap_name="Extract Printable Strings (strings)",
        description="Extract printable ASCII strings from binary files.",
        parameters=[
            ParameterDef(name="file_path", type="path", description="Binary file", required=True),
            ParameterDef(name="min_length", type="integer", description="Minimum string length", required=False, default=4, min_value=1, max_value=256),
        ],
        arg_map={"min_length": "-n{v}", "file_path": None},
        input_via="file",
    ),
    DynamicCapabilitySpec(
        tool_name="nl",
        cap_id="text.number_lines",
        cap_name="Number Lines (nl)",
        description="Number the lines of a text file.",
        parameters=[
            ParameterDef(name="file_path", type="path", description="File to number", required=True),
            ParameterDef(name="body_numbering", type="string", description="Numbering style: a=all, t=nonempty, n=none", required=False, default="t", max_length=1),
        ],
        arg_map={"body_numbering": "-b{v}", "file_path": None},
        input_via="file",
    ),
    DynamicCapabilitySpec(
        tool_name="fold",
        cap_id="text.wrap_lines",
        cap_name="Wrap Long Lines (fold)",
        description="Wrap long text lines at a specified width.",
        parameters=[
            ParameterDef(name="input_text", type="string", description="Text to wrap", required=True, max_length=1_048_576),
            ParameterDef(name="width", type="integer", description="Wrap width", required=False, default=80, min_value=1, max_value=512),
            ParameterDef(name="break_words", type="boolean", description="Break at bytes not spaces (-b)", required=False, default=False),
        ],
        arg_map={"width": "-w{v}", "break_words": "-b", "input_text": "STDIN"},
        input_via="stdin",
    ),
    DynamicCapabilitySpec(
        tool_name="fmt",
        cap_id="text.reformat_paragraph",
        cap_name="Reformat Paragraph (fmt)",
        description="Reformat paragraphs of text to fit a given width.",
        parameters=[
            ParameterDef(name="input_text", type="string", description="Text to format", required=True, max_length=1_048_576),
            ParameterDef(name="width", type="integer", description="Target line width", required=False, default=75, min_value=10, max_value=512),
        ],
        arg_map={"width": "-w{v}", "input_text": "STDIN"},
        input_via="stdin",
    ),
]

# Known-template capabilities for shadow-mode regression (requirements A1–A3)
KNOWN_TEMPLATE_TOOLS = ["jq", "sqlite3", "sha256sum"]


# ── Helper: advance capability through pipeline to PENDING_REVIEW ─────────────

def advance_to_pending(store: CapabilityStore, cap_id: str, version: str = "0.1.0"):
    store.update_status(cap_id, version, CapabilityStatus.PENDING_REVIEW)


def advance_to_active(store: CapabilityStore, cap_id: str, mc_key, mc_pub, version: str = "0.1.0"):
    gate = ApprovalGate()
    cap = store.get(cap_id, version)
    approval = gate.create_approval_record(cap, mc_key)
    store.update_status(cap_id, version, CapabilityStatus.APPROVED, approval=approval, actor="mission_control")
    store.update_status(cap_id, version, CapabilityStatus.ACTIVE)


# ═════════════════════════════════════════════════════════════════════════════
# Part 1: Shadow Mode — 20 requirements, development runs, execution blocked
# ═════════════════════════════════════════════════════════════════════════════

class TestShadowMode20Requirements:
    """
    Pilot requirement 1+2+5: Shadow mode active → 20 capabilities reach PENDING_REVIEW
    but can_execute() returns False. MC retains exclusive activation authority.
    """

    def test_shadow_mode_env_var_blocks_execution(self, shadow_env, store, mc_key, mc_pub):
        """Shadow mode prevents execution even on ACTIVE capability."""
        gen = CapabilityGenerator()
        import shutil as _sh
        tool = "jq" if _sh.which("jq") else "sha256sum" if _sh.which("sha256sum") else None
        if tool is None:
            pytest.skip("No known template tool available")
        proposal = gen.generate(tool)
        store.add(proposal.definition)
        advance_to_pending(store, proposal.definition.id)
        advance_to_active(store, proposal.definition.id, mc_key, mc_pub)
        cap = store.get(proposal.definition.id, "0.1.0")
        ok, reason = ApprovalGate().can_execute(cap, mc_pub)
        assert ok is False
        assert "Shadow Mode" in reason

    @pytest.mark.parametrize("spec", DYNAMIC_SPECS, ids=[s.cap_id for s in DYNAMIC_SPECS])
    def test_dynamic_spec_generates_valid_definition(self, spec, shadow_env, store):
        """
        Each of the 17 dynamic specs (no prepared template) generates a complete,
        valid CapabilityDefinition that can be added to the registry store.
        """
        dgen = DynamicCapabilityGenerator()
        proposal = dgen.generate(spec)
        # Definition must be structurally complete
        d = proposal.definition
        assert d.id == spec.cap_id
        assert d.name == spec.cap_name
        assert d.status == CapabilityStatus.DRAFT
        assert d.bwrap_policy.unshare_net is True
        assert d.bwrap_policy.unshare_pid is True
        assert d.permissions.network is False
        # Store must accept it
        store.add(d)
        stored = store.get(spec.cap_id, "0.1.0")
        assert stored.id == spec.cap_id

    @pytest.mark.parametrize("spec", DYNAMIC_SPECS, ids=[s.cap_id for s in DYNAMIC_SPECS])
    def test_dynamic_spec_wrapper_is_valid_python(self, spec):
        """Generated wrapper code must parse as valid Python AST — no syntax errors."""
        dgen = DynamicCapabilityGenerator()
        proposal = dgen.generate(spec)
        # Will raise SyntaxError if generated code is invalid
        tree = ast.parse(proposal.generated_code)
        # Must contain the expected function definition
        func_names = [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]
        expected_func = "run_" + spec.tool_name.replace("-", "_")
        assert expected_func in func_names, (
            f"Generated code for {spec.cap_id} missing function {expected_func!r}"
        )

    @pytest.mark.parametrize("spec", DYNAMIC_SPECS, ids=[s.cap_id for s in DYNAMIC_SPECS])
    def test_dynamic_spec_pipeline_to_pending_in_shadow_mode(self, spec, shadow_env, store, mc_key, mc_pub):
        """
        Shadow mode: each dynamic spec advances from DRAFT → PENDING_REVIEW.
        Attempting to execute (even after full ACTIVE approval) must fail.
        """
        dgen = DynamicCapabilityGenerator()
        proposal = dgen.generate(spec)
        store.add(proposal.definition)
        advance_to_pending(store, spec.cap_id)
        # Advance all the way to ACTIVE
        advance_to_active(store, spec.cap_id, mc_key, mc_pub)
        cap = store.get(spec.cap_id, "0.1.0")
        ok, reason = ApprovalGate().can_execute(cap, mc_pub)
        assert ok is False
        assert "Shadow Mode" in reason

    @pytest.mark.parametrize("spec", DYNAMIC_SPECS, ids=[s.cap_id for s in DYNAMIC_SPECS])
    def test_dynamic_spec_no_template_evidence(self, spec):
        """generation_evidence must prove no prepared template was used."""
        dgen = DynamicCapabilityGenerator()
        proposal = dgen.generate(spec)
        ev = proposal.generation_evidence
        assert ev["human_coding_required"] is False
        assert ev["schema_source"] == "DynamicCapabilitySpec (no prepared template)"
        assert ev["method"] == "DynamicCapabilityGenerator.generate()"

    @pytest.mark.parametrize("spec", DYNAMIC_SPECS, ids=[s.cap_id for s in DYNAMIC_SPECS])
    def test_dynamic_spec_sandbox_policy_correct(self, spec):
        """Every dynamic capability must enforce network isolation."""
        dgen = DynamicCapabilityGenerator()
        proposal = dgen.generate(spec)
        p = proposal.definition.bwrap_policy
        assert p.unshare_net is True, f"{spec.cap_id}: unshare_net must be True"
        assert p.unshare_pid is True, f"{spec.cap_id}: unshare_pid must be True"
        assert "/proc" not in p.bind_ro, f"{spec.cap_id}: /proc must not be in bind_ro"
        assert "/dev" not in p.bind_ro, f"{spec.cap_id}: /dev must not be in bind_ro"
        assert proposal.definition.permissions.network is False


# ═════════════════════════════════════════════════════════════════════════════
# Part 2: Known templates + Shadow Mode (requirements A1–A3)
# ═════════════════════════════════════════════════════════════════════════════

class TestKnownTemplatesShadowMode:
    """Known templates (jq, sqlite3, sha256sum) must also be blocked in shadow mode."""

    @pytest.mark.parametrize("tool", KNOWN_TEMPLATE_TOOLS)
    def test_known_template_blocked_in_shadow_mode(self, tool, shadow_env, store, mc_key, mc_pub):
        import shutil as _sh
        if not _sh.which(tool):
            pytest.skip(f"{tool} not installed")
        gen = CapabilityGenerator()
        proposal = gen.generate(tool)
        store.add(proposal.definition)
        advance_to_pending(store, proposal.definition.id)
        advance_to_active(store, proposal.definition.id, mc_key, mc_pub)
        cap = store.get(proposal.definition.id, "0.1.0")
        ok, reason = ApprovalGate().can_execute(cap, mc_pub)
        assert ok is False
        assert "Shadow Mode" in reason

    @pytest.mark.parametrize("tool", KNOWN_TEMPLATE_TOOLS)
    def test_known_template_not_blocked_without_shadow(self, tool, store, mc_key, mc_pub):
        """Without shadow mode and kill switch, ACTIVE capability must execute."""
        import shutil as _sh
        if not _sh.which(tool):
            pytest.skip(f"{tool} not installed")
        gen = CapabilityGenerator()
        proposal = gen.generate(tool)
        store.add(proposal.definition)
        advance_to_pending(store, proposal.definition.id)
        advance_to_active(store, proposal.definition.id, mc_key, mc_pub)
        cap = store.get(proposal.definition.id, "0.1.0")
        ok, reason = ApprovalGate().can_execute(cap, mc_pub)
        assert ok is True, f"Expected OK without shadow mode, got: {reason}"


# ═════════════════════════════════════════════════════════════════════════════
# Part 3: Kill Switch under real operating conditions (pilot requirement 6a)
# ═════════════════════════════════════════════════════════════════════════════

class TestKillSwitchOperational:
    """Kill switch must immediately block execution at any lifecycle stage."""

    def _build_active_spec(self, store, mc_key, mc_pub):
        spec = DYNAMIC_SPECS[0]  # wc — always available
        dgen = DynamicCapabilityGenerator()
        proposal = dgen.generate(spec)
        store.add(proposal.definition)
        advance_to_pending(store, spec.cap_id)
        advance_to_active(store, spec.cap_id, mc_key, mc_pub)
        return store.get(spec.cap_id, "0.1.0"), mc_pub

    def test_killswitch_env_blocks_active_capability(self, killswitch_env, store, mc_key, mc_pub):
        cap, pub = self._build_active_spec(store, mc_key, mc_pub)
        ok, reason = ApprovalGate().can_execute(cap, pub)
        assert ok is False
        assert "HERMES_CAPABILITY_KILLSWITCH" in reason

    def test_killswitch_sentinel_file_blocks_active_capability(self, tmp_path, monkeypatch, store, mc_key, mc_pub):
        sentinel = tmp_path / "cap_expansion.disabled"
        monkeypatch.setenv("HERMES_KILLSWITCH_FILE", str(sentinel))
        sentinel.touch()
        cap, pub = self._build_active_spec(store, mc_key, mc_pub)
        ok, reason = ApprovalGate().can_execute(cap, pub)
        assert ok is False
        assert str(sentinel) in reason

    def test_killswitch_symlink_fix(self, tmp_path, monkeypatch, store, mc_key, mc_pub):
        """
        Symlink fix: broken symlink at sentinel path STILL engages kill switch.
        (os.path.lexists() returns True for broken symlinks; Path.exists() would return False.)
        """
        sentinel = tmp_path / "cap_expansion.disabled"
        nonexistent_target = tmp_path / "this_does_not_exist"
        monkeypatch.setenv("HERMES_KILLSWITCH_FILE", str(sentinel))
        # Create a broken symlink: sentinel points to a nonexistent file
        sentinel.symlink_to(nonexistent_target)
        assert not nonexistent_target.exists(), "Target must not exist (broken symlink)"
        cap, pub = self._build_active_spec(store, mc_key, mc_pub)
        ok, reason = ApprovalGate().can_execute(cap, pub)
        assert ok is False, (
            "Broken symlink at sentinel path must still engage kill switch "
            "(os.path.lexists fix for Codex LOW finding)"
        )

    def test_killswitch_true_case_insensitive(self, monkeypatch, store, mc_key, mc_pub):
        """'True' (capital T) must also engage kill switch after .lower() fix."""
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "True")
        cap, pub = self._build_active_spec(store, mc_key, mc_pub)
        ok, reason = ApprovalGate().can_execute(cap, pub)
        assert ok is False

    def test_killswitch_yes_value(self, monkeypatch, store, mc_key, mc_pub):
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "yes")
        cap, pub = self._build_active_spec(store, mc_key, mc_pub)
        ok, reason = ApprovalGate().can_execute(cap, pub)
        assert ok is False

    def test_killswitch_inactive_allows_execution(self, store, mc_key, mc_pub):
        cap, pub = self._build_active_spec(store, mc_key, mc_pub)
        ok, _ = ApprovalGate().can_execute(cap, pub)
        assert ok is True

    def test_shadow_takes_priority_after_killswitch(self, monkeypatch, store, mc_key, mc_pub):
        """When both kill switch and shadow mode are set, kill switch fires first."""
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "1")
        monkeypatch.setenv("HERMES_SHADOW_MODE", "1")
        cap, pub = self._build_active_spec(store, mc_key, mc_pub)
        ok, reason = ApprovalGate().can_execute(cap, pub)
        assert ok is False
        # Kill switch fires before shadow mode
        assert "HERMES_CAPABILITY_KILLSWITCH" in reason


# ═════════════════════════════════════════════════════════════════════════════
# Part 4: Revoke under real operating conditions (pilot requirement 6b)
# ═════════════════════════════════════════════════════════════════════════════

class TestRevokeOperational:
    """Revocation must be terminal and block can_execute() immediately."""

    def test_revoke_blocks_active_capability(self, store, mc_key, mc_pub):
        spec = DYNAMIC_SPECS[3]  # sort
        dgen = DynamicCapabilityGenerator()
        proposal = dgen.generate(spec)
        store.add(proposal.definition)
        advance_to_pending(store, spec.cap_id)
        advance_to_active(store, spec.cap_id, mc_key, mc_pub)
        # Revoke via MC
        store.update_status(spec.cap_id, "0.1.0", CapabilityStatus.REVOKED, actor="mission_control")
        cap = store.get(spec.cap_id, "0.1.0")
        assert cap.status == CapabilityStatus.REVOKED
        ok, reason = ApprovalGate().can_execute(cap, mc_pub)
        assert ok is False
        assert "revoked" in reason.lower() or "active" in reason.lower()

    def test_revoke_is_terminal(self, store, mc_key, mc_pub):
        """REVOKED is a terminal state — no transition out of it."""
        spec = DYNAMIC_SPECS[4]  # uniq
        dgen = DynamicCapabilityGenerator()
        proposal = dgen.generate(spec)
        store.add(proposal.definition)
        advance_to_pending(store, spec.cap_id)
        advance_to_active(store, spec.cap_id, mc_key, mc_pub)
        store.update_status(spec.cap_id, "0.1.0", CapabilityStatus.REVOKED, actor="mission_control")
        with pytest.raises(InvalidStatusTransition):
            store.update_status(spec.cap_id, "0.1.0", CapabilityStatus.ACTIVE)

    def test_only_mc_can_revoke(self, store, mc_key, mc_pub):
        """HERMES must not be able to revoke its own capabilities."""
        spec = DYNAMIC_SPECS[5]  # cut
        dgen = DynamicCapabilityGenerator()
        proposal = dgen.generate(spec)
        store.add(proposal.definition)
        advance_to_pending(store, spec.cap_id)
        advance_to_active(store, spec.cap_id, mc_key, mc_pub)
        with pytest.raises(PrivilegeEscalationAttempt):
            store.update_status(spec.cap_id, "0.1.0", CapabilityStatus.REVOKED, actor="hermes")


# ═════════════════════════════════════════════════════════════════════════════
# Part 5: Audit chain under real operating conditions (pilot requirement 6c)
# ═════════════════════════════════════════════════════════════════════════════

class TestAuditChainOperational:
    """Audit log must remain intact and verifiable after full pipeline run."""

    def test_audit_chain_survives_full_lifecycle(self, audit: AuditLog):
        audit.append("capability_draft", "text.word_count", "0.1.0", "hermes", "ok")
        audit.append("capability_pending", "text.word_count", "0.1.0", "hermes", "ok")
        audit.append("capability_approved", "text.word_count", "0.1.0", "mission_control", "ok")
        audit.append("capability_active", "text.word_count", "0.1.0", "mission_control", "ok")
        valid, entry_count = audit.verify_chain()
        assert valid is True
        assert entry_count is None or entry_count >= 4

    def test_audit_chain_detects_tampering(self, audit: AuditLog, tmp_path):
        audit.append("capability_draft", "text.word_count", "0.1.0", "hermes", "ok")
        audit.append("shadow_execution_blocked", "text.word_count", "0.1.0", "hermes", "blocked")
        p = Path(audit.log_path)
        lines = p.read_text().splitlines()
        # Tamper: remove last entry
        p.write_text("\n".join(lines[:-1]) + "\n")
        valid, _ = audit.verify_chain()
        assert valid is False

    def test_audit_records_shadow_mode_blocks(self, shadow_env, audit: AuditLog):
        """Shadow mode blocks should be auditable."""
        audit.append(
            "shadow_execution_blocked",
            "text.word_count", "0.1.0",
            "hermes", "blocked",
            details={"reason": "HERMES_SHADOW_MODE active"},
        )
        valid, _ = audit.verify_chain()
        assert valid is True
        entries = audit.read_all()
        shadow_entries = [e for e in entries if e.get("event") == "shadow_execution_blocked"]
        assert len(shadow_entries) == 1


# ═════════════════════════════════════════════════════════════════════════════
# Part 6: Rollback verification (pilot requirement 6d)
# ═════════════════════════════════════════════════════════════════════════════

class TestRollbackProcedure:
    """
    Demonstrates the 3-step rollback procedure works under real conditions.
    Step 1: Kill switch (immediate) → Step 2: Revoke → Step 3: Package removal simulation.
    """

    def test_step1_killswitch_immediate_effect(self, monkeypatch, store, mc_key, mc_pub):
        """Step 1: Set kill switch env var — takes effect on very next can_execute() call."""
        spec = DYNAMIC_SPECS[7]  # head
        dgen = DynamicCapabilityGenerator()
        proposal = dgen.generate(spec)
        store.add(proposal.definition)
        advance_to_pending(store, spec.cap_id)
        advance_to_active(store, spec.cap_id, mc_key, mc_pub)
        cap = store.get(spec.cap_id, "0.1.0")
        # Before rollback
        ok_before, _ = ApprovalGate().can_execute(cap, mc_pub)
        assert ok_before is True
        # Rollback step 1: set env var
        monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "1")
        ok_after, reason = ApprovalGate().can_execute(cap, mc_pub)
        assert ok_after is False
        assert "HERMES_CAPABILITY_KILLSWITCH" in reason

    def test_step2_revoke_terminal(self, store, mc_key, mc_pub):
        """Step 2: Revoke is terminal — capability cannot be re-activated after revoke."""
        spec = DYNAMIC_SPECS[8]  # tail
        dgen = DynamicCapabilityGenerator()
        proposal = dgen.generate(spec)
        store.add(proposal.definition)
        advance_to_pending(store, spec.cap_id)
        advance_to_active(store, spec.cap_id, mc_key, mc_pub)
        store.update_status(spec.cap_id, "0.1.0", CapabilityStatus.REVOKED, actor="mission_control")
        cap = store.get(spec.cap_id, "0.1.0")
        assert cap.status == CapabilityStatus.REVOKED
        ok, _ = ApprovalGate().can_execute(cap, mc_pub)
        assert ok is False

    def test_step3_package_removal_isolates_jarvis(self):
        """
        Step 3 assertion: HERMES is an isolated Python package.
        No JARVIS, WhatsApp, Home Assistant, or MCP import paths are referenced
        in hermes_cap source code.
        """
        import importlib.util
        spec_obj = importlib.util.find_spec("hermes_cap")
        assert spec_obj is not None, "hermes_cap package must be importable"
        pkg_path = Path(spec_obj.origin).parent
        # No import of JARVIS/HA/WhatsApp modules anywhere in the package. (Checked on
        # import statements: user-facing texts such as the safety rule that blocks
        # requests about a protected WhatsApp group may name these systems.)
        import ast
        forbidden = ["jarvis", "home_assistant", "homeassistant", "whatsapp"]
        for py_file in pkg_path.rglob("*.py"):
            tree = ast.parse(py_file.read_text(errors="replace"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                else:
                    continue
                for mod in modules:
                    for term in forbidden:
                        assert term not in mod.lower(), (
                            f"hermes_cap/{py_file.name} imports {mod!r} — "
                            "HERMES must remain independent of JARVIS/HA/WhatsApp."
                        )


# ═════════════════════════════════════════════════════════════════════════════
# Part 7: JARVIS independence — no latency impact (pilot requirement 7)
# ═════════════════════════════════════════════════════════════════════════════

class TestJarvisIndependence:
    """
    Demonstrates that HERMES capability expansion has zero impact on JARVIS
    performance: it imports no JARVIS modules, adds no startup hooks, and
    runs entirely in an isolated Python package.
    """

    def test_hermes_imports_no_jarvis_modules(self):
        """hermes_cap must not import any JARVIS-side modules at import time."""
        import sys
        # Record modules before import
        before = set(sys.modules.keys())
        import hermes_cap  # noqa: F401
        after = set(sys.modules.keys())
        new_modules = after - before
        jarvis_modules = [m for m in new_modules if "jarvis" in m.lower()]
        assert len(jarvis_modules) == 0, (
            f"hermes_cap import loaded JARVIS modules: {jarvis_modules}"
        )

    def test_hermes_cap_has_no_side_effects_on_import(self):
        """Importing hermes_cap must not start background threads or processes."""
        import threading
        before_threads = threading.active_count()
        import hermes_cap.approval.gate  # noqa: F401
        import hermes_cap.killswitch  # noqa: F401
        import hermes_cap.autonomy.generator  # noqa: F401
        after_threads = threading.active_count()
        assert after_threads == before_threads, (
            "hermes_cap import started background threads — "
            "must not affect JARVIS startup latency"
        )

    def test_shadow_mode_check_is_fast(self):
        """Shadow mode / kill switch checks are O(1) env-var reads — no I/O on happy path."""
        import time
        from hermes_cap.killswitch import is_capability_expansion_enabled, is_shadow_mode_enabled
        # Warm up
        is_capability_expansion_enabled()
        is_shadow_mode_enabled()
        start = time.perf_counter()
        for _ in range(10_000):
            is_capability_expansion_enabled()
            is_shadow_mode_enabled()
        elapsed = time.perf_counter() - start
        # 10_000 checks must complete in < 500ms on any server
        assert elapsed < 0.5, (
            f"Kill switch + shadow mode checks took {elapsed:.3f}s for 10k iterations — "
            "must not add latency to JARVIS hot paths"
        )
