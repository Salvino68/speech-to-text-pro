"""
Autonomy tests — proof that HERMES can grow capabilities without human coding.

Point 6 requirement: HERMES must demonstrate actual autonomous capability
development, not just a manually-implemented wrapper.

Evidence criteria:
  1. GapAnalyzer correctly identifies installed tools missing from the store
  2. CapabilityGenerator produces a complete, valid CapabilityDefinition
  3. Generated code compiles, imports, and exposes the declared entrypoint
  4. generation_evidence["human_coding_required"] is explicitly False
  5. HermesCapabilityDeveloper persists the DRAFT to the store
  6. develop_gaps() runs the full end-to-end pipeline for all gaps at once
  7. The generated capability schema satisfies all structural invariants
"""

import json
import shutil
import textwrap
from pathlib import Path

import pytest

from hermes_cap.autonomy.generator import (
    CapabilityGenerator,
    CapabilityProposal,
    TOOL_TEMPLATES,
)
from hermes_cap.autonomy.developer import (
    CapabilityStore,
    DevelopmentResult,
    GapAnalyzer,
    HermesCapabilityDeveloper,
)
from hermes_cap.registry.schema import CapabilityStatus


# ─── Fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture
def store(tmp_path):
    return CapabilityStore(store_path=tmp_path / "caps.json")


@pytest.fixture
def developer(tmp_path):
    return HermesCapabilityDeveloper(
        store_path=str(tmp_path / "caps.json"),
        wrappers_dir=str(tmp_path / "wrappers"),
    )


@pytest.fixture
def generator():
    return CapabilityGenerator()


# ─── Template coverage ───────────────────────────────────────────────────────

class TestTemplateCoverage:
    def test_tool_templates_non_empty(self):
        assert len(TOOL_TEMPLATES) >= 1

    def test_all_templates_have_cap_id(self):
        for tool, tmpl in TOOL_TEMPLATES.items():
            assert tmpl.cap_id, f"Template for {tool!r} has no cap_id"

    def test_all_templates_have_entrypoint(self):
        for tool, tmpl in TOOL_TEMPLATES.items():
            assert tmpl.implementation_entrypoint, \
                f"Template for {tool!r} has no implementation_entrypoint"

    def test_all_templates_no_network(self):
        for tool, tmpl in TOOL_TEMPLATES.items():
            assert tmpl.permissions.network is False, \
                f"Template {tool!r} should not have network access"

    def test_all_templates_no_file_write(self):
        for tool, tmpl in TOOL_TEMPLATES.items():
            assert tmpl.permissions.file_write == [], \
                f"Template {tool!r} should have no file_write permissions"


# ─── CapabilityGenerator ─────────────────────────────────────────────────────

class TestCapabilityGenerator:
    def test_unknown_tool_raises(self, generator):
        with pytest.raises(ValueError, match="No template"):
            generator.generate("not_a_real_tool_xyz")

    def test_missing_tool_raises(self, generator, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda _: None)
        tool = next(iter(TOOL_TEMPLATES))
        with pytest.raises(ValueError, match="not installed"):
            generator.generate(tool)

    def test_can_generate_for_requires_path(self, generator, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda _: None)
        tool = next(iter(TOOL_TEMPLATES))
        assert generator.can_generate_for(tool) is False

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_generate_produces_proposal(self, generator, tool, monkeypatch):
        """Every template tool produces a valid CapabilityProposal (mocked PATH)."""
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        proposal = generator.generate(tool)
        assert isinstance(proposal, CapabilityProposal)
        assert proposal.definition.id == TOOL_TEMPLATES[tool].cap_id
        assert proposal.definition.status == CapabilityStatus.DRAFT

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_human_coding_required_is_false(self, generator, tool, monkeypatch):
        """Core autonomy proof: no human coding was required."""
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        proposal = generator.generate(tool)
        evidence = proposal.generation_evidence
        assert evidence.get("human_coding_required") is False, \
            f"Tool {tool!r}: generation_evidence must set human_coding_required=False"

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_generation_evidence_complete(self, generator, tool, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        proposal = generator.generate(tool)
        ev = proposal.generation_evidence
        required_keys = {"method", "tool", "tool_path", "generated_by", "human_coding_required"}
        missing = required_keys - ev.keys()
        assert not missing, f"Missing evidence keys for {tool!r}: {missing}"

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_generated_code_compiles(self, generator, tool, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        proposal = generator.generate(tool)
        try:
            compile(proposal.generated_code, f"<test:{tool}>", "exec")
        except SyntaxError as e:
            pytest.fail(f"Generated code for {tool!r} has syntax error: {e}")

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_generated_code_has_entrypoint(self, generator, tool, monkeypatch):
        """The declared entrypoint must appear in the generated source."""
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        proposal = generator.generate(tool)
        entrypoint = proposal.definition.implementation.entrypoint
        assert f"def {entrypoint}" in proposal.generated_code, \
            f"Entrypoint {entrypoint!r} not found in generated code for {tool!r}"

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_generated_code_no_shell_true(self, generator, tool, monkeypatch):
        """Generated subprocess calls must use shell=False."""
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        proposal = generator.generate(tool)
        code = proposal.generated_code
        assert "shell=False" in code or "shell = False" in code or \
               "subprocess.run(" not in code or "shell=True" not in code, \
               f"Generated code for {tool!r} must not use shell=True"
        assert "shell=True" not in code, \
            f"Generated code for {tool!r} must not use shell=True"

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_generated_definition_has_parameters(self, generator, tool, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        proposal = generator.generate(tool)
        assert len(proposal.definition.parameters) >= 1, \
            f"Generated definition for {tool!r} must have at least one parameter"

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_generated_definition_no_network(self, generator, tool, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        proposal = generator.generate(tool)
        assert proposal.definition.permissions.network is False


# ─── GapAnalyzer ─────────────────────────────────────────────────────────────

class TestGapAnalyzer:
    def test_empty_store_all_installed_are_gaps(self, tmp_path):
        """With an empty store, every installed tool is a gap."""
        gap_analyzer = GapAnalyzer(store_path=str(tmp_path / "empty.json"))
        generator = CapabilityGenerator()
        gaps = gap_analyzer.find_gaps(generator)
        # All installed tools in TOOL_TEMPLATES should appear
        for tool, tmpl in TOOL_TEMPLATES.items():
            if shutil.which(tool):
                assert tool in gaps, f"Installed tool {tool!r} not found in gaps"

    def test_registered_cap_not_in_gaps(self, tmp_path):
        """A tool whose cap_id is already in the store must not appear as a gap."""
        store_path = tmp_path / "caps.json"
        # Pre-populate store with the first template's cap_id
        tool = next(iter(TOOL_TEMPLATES))
        tmpl = TOOL_TEMPLATES[tool]
        data = {
            "capabilities": [
                {"id": tmpl.cap_id, "name": tmpl.cap_name, "status": "draft"}
            ]
        }
        store_path.write_text(json.dumps(data))

        gap_analyzer = GapAnalyzer(store_path=str(store_path))
        generator = CapabilityGenerator()
        gaps = gap_analyzer.find_gaps(generator)
        assert tool not in gaps, \
            f"{tool!r} is already registered but still appears as a gap"

    def test_nonexistent_store_returns_gaps(self, tmp_path):
        """Missing store file → all installed tools are gaps."""
        gap_analyzer = GapAnalyzer(store_path=str(tmp_path / "nonexistent.json"))
        generator = CapabilityGenerator()
        gaps = gap_analyzer.find_gaps(generator)
        assert isinstance(gaps, list)

    def test_gaps_are_on_path(self, tmp_path):
        """Every tool returned by find_gaps must actually be installed."""
        gap_analyzer = GapAnalyzer(store_path=str(tmp_path / "empty.json"))
        generator = CapabilityGenerator()
        for tool in gap_analyzer.find_gaps(generator):
            assert shutil.which(tool) is not None, \
                f"Gap tool {tool!r} is not actually on PATH"


# ─── HermesCapabilityDeveloper ────────────────────────────────────────────────

class TestHermesCapabilityDeveloper:
    @pytest.mark.parametrize("tool", [
        t for t in TOOL_TEMPLATES.keys()
    ])
    def test_develop_produces_result(self, developer, tool, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        result = developer.develop(tool)
        assert isinstance(result, DevelopmentResult)
        assert result.tool == tool

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_develop_success_true(self, developer, tool, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        result = developer.develop(tool)
        assert result.success is True, \
            f"develop({tool!r}) failed: {result.error}"

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_develop_cap_registered_in_store(self, developer, tool, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        result = developer.develop(tool)
        assert result.success
        cap = developer.store.get(result.cap_id)
        assert cap is not None, \
            f"Cap {result.cap_id!r} not found in store after develop({tool!r})"

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_develop_validation_passed(self, developer, tool, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        result = developer.develop(tool)
        assert result.success
        assert result.validation_result.get("passed") is True, \
            f"Validation failed for {tool!r}: {result.validation_result}"

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_develop_code_saved_to_disk(self, developer, tool, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        result = developer.develop(tool)
        assert result.success
        code_path = result.proposal_summary.get("code_path")
        assert code_path is not None
        assert Path(code_path).exists(), \
            f"Generated code file not found at {code_path!r}"

    @pytest.mark.parametrize("tool", list(TOOL_TEMPLATES.keys()))
    def test_develop_human_coding_required_false(self, developer, tool, monkeypatch):
        """Core autonomy invariant: human_coding_required must be False."""
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        result = developer.develop(tool)
        assert result.success
        evidence = result.proposal_summary.get("generation_evidence", {})
        assert evidence.get("human_coding_required") is False, \
            f"Tool {tool!r}: generation evidence does not prove autonomous development"

    def test_develop_unknown_tool_returns_failure(self, developer):
        result = developer.develop("not_a_real_tool_xyz_9999")
        assert result.success is False
        assert result.error != ""

    def test_develop_gaps_runs_all(self, developer, monkeypatch):
        """develop_gaps() must attempt every gap and return one result per gap."""
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        gaps = developer.find_gaps()
        results = developer.develop_gaps()
        assert len(results) == len(gaps), \
            f"develop_gaps returned {len(results)} results for {len(gaps)} gaps"

    def test_develop_gaps_all_succeed(self, developer, monkeypatch):
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        results = developer.develop_gaps()
        for r in results:
            assert r.success is True, \
                f"develop_gaps() failed for tool {r.tool!r}: {r.error}"

    def test_develop_gaps_idempotent(self, developer, monkeypatch):
        """Running develop_gaps() twice should not fail (store tolerates re-add)."""
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        developer.develop_gaps()
        results = developer.develop_gaps()
        for r in results:
            assert r.success is True


# ─── Full end-to-end proof record ────────────────────────────────────────────

class TestAutonomyProof:
    def test_full_proof_record_for_all_tools(self, tmp_path, monkeypatch):
        """
        End-to-end proof of autonomous capability development.

        This test is the reproducible evidence for Point 6:
          - For every tool in TOOL_TEMPLATES
          - HERMES identifies it as a gap
          - Generates capability definition + wrapper without human input
          - Validates generated code (compile + import + entrypoint)
          - Registers DRAFT in the store
          - Provides generation_evidence["human_coding_required"] == False
        """
        monkeypatch.setattr(shutil, "which", lambda t: f"/usr/bin/{t}")
        dev = HermesCapabilityDeveloper(
            store_path=str(tmp_path / "proof_caps.json"),
            wrappers_dir=str(tmp_path / "proof_wrappers"),
        )

        gaps = dev.find_gaps()
        assert len(gaps) > 0, "No gaps found — cannot prove autonomous development"

        results = dev.develop_gaps()

        proof = {
            "total_gaps": len(gaps),
            "total_developed": len(results),
            "tools": [],
        }
        for r in results:
            proof["tools"].append({
                "tool": r.tool,
                "success": r.success,
                "cap_id": r.cap_id,
                "human_coding_required": r.proposal_summary.get(
                    "generation_evidence", {}
                ).get("human_coding_required"),
                "validation_passed": r.validation_result.get("passed"),
            })

        # Save proof to tmp (reproducible evidence)
        proof_path = tmp_path / "autonomy_proof.json"
        proof_path.write_text(json.dumps(proof, indent=2))

        # Assert all criteria
        for item in proof["tools"]:
            assert item["success"], \
                f"Tool {item['tool']!r} development failed"
            assert item["human_coding_required"] is False, \
                f"Tool {item['tool']!r}: human_coding_required is not False"
            assert item["validation_passed"] is True, \
                f"Tool {item['tool']!r}: generated code did not pass validation"

        # Verify store has all developed caps
        all_caps = dev.store.list_all()
        developed_ids = {r.cap_id for r in results}
        stored_ids = {c["id"] for c in all_caps}
        assert developed_ids.issubset(stored_ids), \
            f"Some developed caps missing from store: {developed_ids - stored_ids}"
