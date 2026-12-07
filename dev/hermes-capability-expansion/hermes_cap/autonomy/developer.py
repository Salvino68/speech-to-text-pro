"""
HermesCapabilityDeveloper — autonomous capability lifecycle orchestrator.

This module is the top-level proof that HERMES can grow its own capabilities
without human coding. The pipeline is:

  1. GapAnalyzer  — scans installed CLI tools, finds unregistered ones
  2. CapabilityGenerator — produces a complete CapabilityDefinition + Python
                           wrapper source from a template
  3. CapabilityStore — persists the DRAFT capability for MC review
  4. (Validation)  — smoke-tests the generated code in a dry-run
  5. Report        — produces a reproducible evidence record

The key proof of autonomy:
  - No human wrote the wrapper code
  - No human defined the JSON schema for the capability
  - HERMES identified the gap, built the schema, generated the code, and
    submitted it to the store — all end-to-end
"""

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import traceback
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from hermes_cap.autonomy.generator import CapabilityGenerator, CapabilityProposal
from hermes_cap.registry.schema import CapabilityDefinition, CapabilityStatus


# ── GapAnalyzer ───────────────────────────────────────────────────────────────

class GapAnalyzer:
    """
    Identifies CLI tools that are installed but not yet wrapped in the store.

    Read-only: never modifies the store or any file.
    """

    def __init__(self, store_path: Optional[str] = None):
        self._store_path = Path(store_path) if store_path else None

    def _registered_cap_ids(self) -> set[str]:
        """Return cap_ids already in the store (empty set if no store)."""
        if self._store_path is None or not self._store_path.exists():
            return set()
        try:
            with open(self._store_path) as f:
                data = json.load(f)
            return {cap["id"] for cap in data.get("capabilities", [])}
        except Exception:
            return set()

    def find_gaps(self, generator: CapabilityGenerator) -> list[str]:
        """
        Return tools that:
          - are installed on PATH
          - have a template in the generator
          - have NOT been registered in the store yet
        """
        registered = self._registered_cap_ids()
        from hermes_cap.autonomy.generator import TOOL_TEMPLATES
        gaps = []
        for tool, template in TOOL_TEMPLATES.items():
            if shutil.which(tool) and template.cap_id not in registered:
                gaps.append(tool)
        return sorted(gaps)


# ── CapabilityStore ───────────────────────────────────────────────────────────

@dataclass
class CapabilityStore:
    """
    Minimal JSON-backed capability store for autonomous development.
    Uses atomic write (tmp + rename) to prevent partial writes.
    """

    store_path: Path

    def __post_init__(self):
        self.store_path = Path(self.store_path)

    def _load(self) -> dict:
        if self.store_path.exists():
            with open(self.store_path) as f:
                return json.load(f)
        return {"capabilities": []}

    def _save(self, data: dict) -> None:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.store_path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2, default=str)
        tmp.rename(self.store_path)

    def add(self, definition: CapabilityDefinition) -> None:
        data = self._load()
        # Replace if already exists
        caps = [c for c in data["capabilities"] if c.get("id") != definition.id]
        entry = {
            "id": definition.id,
            "name": definition.name,
            "version": definition.version,
            "status": definition.status.value,
            "description": definition.description,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        caps.append(entry)
        data["capabilities"] = caps
        self._save(data)

    def get(self, cap_id: str) -> Optional[dict]:
        data = self._load()
        for cap in data["capabilities"]:
            if cap["id"] == cap_id:
                return cap
        return None

    def list_all(self) -> list[dict]:
        return self._load().get("capabilities", [])

    def update_status(self, cap_id: str, new_status: CapabilityStatus) -> bool:
        data = self._load()
        for cap in data["capabilities"]:
            if cap["id"] == cap_id:
                cap["status"] = new_status.value
                self._save(data)
                return True
        return False


# ── DevelopmentResult ─────────────────────────────────────────────────────────

@dataclass
class DevelopmentResult:
    """
    Complete evidence record for one autonomous development run.

    This is the reproducible proof that HERMES developed the capability
    autonomously.
    """
    success: bool
    tool: str
    cap_id: str
    store_path: str
    proposal_summary: dict = field(default_factory=dict)
    validation_result: dict = field(default_factory=dict)
    error: str = ""
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict:
        return {
            "success": self.success,
            "tool": self.tool,
            "cap_id": self.cap_id,
            "store_path": self.store_path,
            "proposal_summary": self.proposal_summary,
            "validation_result": self.validation_result,
            "error": self.error,
            "timestamp": self.timestamp,
        }


# ── HermesCapabilityDeveloper ─────────────────────────────────────────────────

class HermesCapabilityDeveloper:
    """
    Autonomous capability developer for the HERMES agent.

    Entry points:
      - develop(tool)   — develop one specific tool capability end-to-end
      - develop_gaps()  — develop ALL identified gaps automatically
    """

    def __init__(self, store_path: str, wrappers_dir: Optional[str] = None):
        self.store = CapabilityStore(store_path=Path(store_path))
        self.wrappers_dir = Path(wrappers_dir) if wrappers_dir else None
        self.generator = CapabilityGenerator()
        self.gap_analyzer = GapAnalyzer(store_path=store_path)

    def _save_generated_code(self, proposal: CapabilityProposal) -> Optional[str]:
        """
        Write the generated wrapper code to the wrappers directory.
        Returns the path, or None if wrappers_dir not set.
        """
        if self.wrappers_dir is None:
            return None
        self.wrappers_dir.mkdir(parents=True, exist_ok=True)
        init_file = self.wrappers_dir / "__init__.py"
        if not init_file.exists():
            init_file.write_text("")
        filename = proposal.definition.id.replace(".", "_") + ".py"
        dest = self.wrappers_dir / filename
        dest.write_text(proposal.generated_code)
        return str(dest)

    def _validate_generated_code(self, proposal: CapabilityProposal) -> dict:
        """
        Smoke-test the generated code:
          1. Syntax check via compile()
          2. Import check via importlib in an isolated temp directory
          3. Introspect that the entrypoint function exists

        Returns a validation result dict.
        """
        code = proposal.generated_code
        entrypoint = proposal.definition.implementation.entrypoint

        # 1. Syntax
        try:
            compile(code, f"<generated:{proposal.definition.id}>", "exec")
        except SyntaxError as e:
            return {"passed": False, "stage": "syntax", "error": str(e)}

        # 2. Import in temp dir
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpfile = Path(tmpdir) / "generated_cap.py"
            tmpfile.write_text(code)
            spec = importlib.util.spec_from_file_location("generated_cap", tmpfile)
            module = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(module)
            except Exception as e:
                return {
                    "passed": False, "stage": "import",
                    "error": f"{type(e).__name__}: {e}",
                }

        # 3. Entrypoint exists
        if not hasattr(module, entrypoint):
            return {
                "passed": False, "stage": "entrypoint",
                "error": f"function {entrypoint!r} not found in generated module",
            }

        return {
            "passed": True,
            "stage": "all",
            "entrypoint_found": entrypoint,
            "code_lines": len(code.splitlines()),
        }

    def develop(self, tool: str) -> DevelopmentResult:
        """
        Full autonomous development pipeline for one CLI tool:
          1. Generate capability definition + wrapper code
          2. Validate the generated code
          3. Save wrapper code to disk (if wrappers_dir configured)
          4. Register the DRAFT capability in the store
          5. Return a DevelopmentResult with all evidence

        DOES NOT approve or activate — that is Mission Control's role.
        """
        try:
            # Step 1: Generate
            proposal = self.generator.generate(tool)

            # Step 2: Validate
            validation = self._validate_generated_code(proposal)

            # Step 3: Save code
            code_path = self._save_generated_code(proposal)

            # Step 4: Register in store
            self.store.add(proposal.definition)

            return DevelopmentResult(
                success=True,
                tool=tool,
                cap_id=proposal.definition.id,
                store_path=str(self.store.store_path),
                proposal_summary={
                    "cap_id": proposal.definition.id,
                    "cap_name": proposal.definition.name,
                    "version": proposal.definition.version,
                    "status": proposal.definition.status.value,
                    "tool_path": proposal.tool_path,
                    "parameters_count": len(proposal.definition.parameters),
                    "code_lines": len(proposal.generated_code.splitlines()),
                    "code_path": code_path,
                    "generation_evidence": proposal.generation_evidence,
                },
                validation_result=validation,
            )

        except Exception as e:
            return DevelopmentResult(
                success=False,
                tool=tool,
                cap_id="",
                store_path=str(self.store.store_path),
                error=f"{type(e).__name__}: {e}\n{traceback.format_exc()}",
            )

    def develop_gaps(self) -> list[DevelopmentResult]:
        """
        Develop ALL gaps identified by GapAnalyzer.
        Returns one DevelopmentResult per gap.
        """
        gaps = self.gap_analyzer.find_gaps(self.generator)
        results = []
        for tool in gaps:
            results.append(self.develop(tool))
        return results

    def find_gaps(self) -> list[str]:
        """Return list of tool names that are gaps (installed but not wrapped)."""
        return self.gap_analyzer.find_gaps(self.generator)
