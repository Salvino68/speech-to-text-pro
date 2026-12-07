import shutil
from dataclasses import dataclass, field
from typing import Optional

from hermes_cap.registry.schema import CapabilityStatus
from hermes_cap.registry.store import CapabilityStore


# ─── Static Inventories ──────────────────────────────────────────────────────

KNOWN_MCP_SERVERS: dict[str, list[str]] = {
    "AgentMail": ["email_send", "email_receive", "email_draft", "calendar_create"],
    "Claude_Code_Remote": ["session_management", "repo_access", "scheduled_tasks"],
    "Claude_Docs": ["document_create", "document_edit", "document_read"],
    "Etherscan": ["blockchain_query"],
    "Firecrawl": ["web_search", "web_scrape", "structured_data_extraction"],
    "Fireflies": ["meeting_transcript", "meeting_summary"],
    "Gmail": ["email_send", "email_receive", "email_search", "email_draft"],
    "Google_Calendar": ["calendar_create", "calendar_read", "calendar_update"],
    "Google_Drive": ["file_read", "file_write", "file_search", "file_share"],
    "Hugging_Face": ["ml_model_inference", "dataset_access", "model_training_launch"],
    "ICD-10_Codes": ["medical_code_lookup", "medical_code_search"],
    "Notion": ["workspace_read", "workspace_write", "database_query", "calendar_create"],
    "Perplexity_Computer": ["ai_search", "dashboard_import"],
    "PubMed": ["medical_literature_search", "article_read"],
    "Remote_Desktop_Commander": ["remote_file_read", "remote_file_write", "remote_process"],
    "Send": ["html_document_publish"],
    "Tavily": ["web_research", "web_search"],
    "TinyFish": ["web_automation", "web_scrape", "dataset_populate"],
    "Vercel": ["deployment", "serverless_function"],
    "Wolfram": ["math_computation", "knowledge_query"],
    "github": ["repo_read", "pr_create", "issue_manage"],
}

CLI_TOOLS_TO_CHECK: list[tuple[str, list[str]]] = [
    ("ffmpeg",      ["audio_convert", "video_convert", "media_probe"]),
    ("ffprobe",     ["media_probe"]),
    ("convert",     ["image_convert", "image_resize", "image_annotate"]),
    ("tesseract",   ["ocr_image_to_text"]),
    ("sqlite3",     ["local_database_query"]),
    ("jq",          ["json_transform", "json_query"]),
    ("sox",         ["audio_convert", "audio_analysis"]),
    ("libreoffice", ["document_create", "document_convert", "spreadsheet_create"]),
    ("pandoc",      ["document_convert"]),
    ("pdftk",       ["pdf_merge", "pdf_split"]),
    ("pdftotext",   ["pdf_text_extract"]),
    ("systemctl",   ["service_status_read"]),
    ("journalctl",  ["log_read"]),
    ("git",         ["version_control"]),
    ("python3",     ["scripting"]),
]

# CLI tools worth installing + whether they are CLI-Anything candidates
INSTALL_RECOMMENDATIONS: dict[str, dict] = {
    "tesseract": {
        "capability": "ocr_image_to_text",
        "action": "apt install tesseract-ocr",
        "value": "OCR for local image files, offline, no cloud dependency",
        "cli_anything_candidate": True,
    },
    "sqlite3": {
        "capability": "local_database_query",
        "action": "apt install sqlite3",
        "value": "local structured data storage without cloud",
        "cli_anything_candidate": True,
    },
    "sox": {
        "capability": "audio_analysis",
        "action": "apt install sox",
        "value": "audio format stats and silence detection",
        "cli_anything_candidate": True,
    },
    "pandoc": {
        "capability": "document_convert",
        "action": "apt install pandoc",
        "value": "markdown/rst/latex → docx/pdf, supplements LibreOffice",
        "cli_anything_candidate": False,
    },
}


# ─── Report Dataclass ────────────────────────────────────────────────────────

@dataclass
class GapReport:
    covered_by_mcp: dict[str, list[str]] = field(default_factory=dict)
    covered_by_cli: dict[str, str] = field(default_factory=dict)
    covered_by_registry: dict[str, str] = field(default_factory=dict)
    absent_cli: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)
    recommendations: list[dict] = field(default_factory=list)


# ─── Analyzer ────────────────────────────────────────────────────────────────

class GapAnalyzer:
    """
    Read-only capability gap analysis.

    Checks coverage order:
      1. Known MCP servers
      2. Native CLI tools on PATH
      3. Registered+active capabilities in the store

    Reports gaps and recommendations but NEVER auto-registers capabilities.
    Every new capability requires explicit Mission Control approval.
    """

    def __init__(self, store: Optional[CapabilityStore] = None):
        self.store = store

    def scan_mcp_coverage(self) -> dict[str, list[str]]:
        """Return task → [server, ...] mapping from the static MCP inventory."""
        task_to_servers: dict[str, list[str]] = {}
        for server, tasks in KNOWN_MCP_SERVERS.items():
            for task in tasks:
                task_to_servers.setdefault(task, []).append(server)
        return task_to_servers

    def scan_native_cli(self) -> tuple[dict[str, str], list[str]]:
        """Return (task→tool@path, absent_tools) from PATH."""
        covered: dict[str, str] = {}
        absent: list[str] = []
        for tool, tasks in CLI_TOOLS_TO_CHECK:
            path = shutil.which(tool)
            if path:
                for task in tasks:
                    if task not in covered:
                        covered[task] = f"{tool}@{path}"
            else:
                absent.append(tool)
        return covered, absent

    def scan_registry(self) -> dict[str, str]:
        """Return side_effect→cap_id for all ACTIVE capabilities in the store."""
        if not self.store:
            return {}
        result: dict[str, str] = {}
        for cap in self.store.list_active():
            for effect in cap.side_effects:
                result[effect] = cap.id
        return result

    def analyze(self) -> GapReport:
        mcp = self.scan_mcp_coverage()
        cli, absent_cli = self.scan_native_cli()
        reg = self.scan_registry()

        all_tasks = set(mcp) | set(cli) | set(reg)
        gaps = sorted(t for t in all_tasks if t not in mcp and t not in cli and t not in reg)

        return GapReport(
            covered_by_mcp=mcp,
            covered_by_cli=cli,
            covered_by_registry=reg,
            absent_cli=absent_cli,
            gaps=gaps,
            recommendations=self._make_recommendations(mcp, cli, absent_cli, reg),
        )

    def _make_recommendations(
        self,
        mcp: dict,
        cli: dict,
        absent: list[str],
        registry: dict,
    ) -> list[dict]:
        recs: list[dict] = []

        # Priority installs for absent CLI tools
        for tool, info in INSTALL_RECOMMENDATIONS.items():
            if tool in absent:
                recs.append(
                    {
                        "type": "install_cli",
                        "tool": tool,
                        "capability": info["capability"],
                        "action": info["action"],
                        "value": info["value"],
                        "cli_anything_candidate": info["cli_anything_candidate"],
                        "approval_required": True,
                    }
                )

        # CLI-Anything harness candidates: present CLI tools not covered by MCP or registry
        for tool_name, tasks in CLI_TOOLS_TO_CHECK:
            path = shutil.which(tool_name)
            if not path:
                continue
            for task in tasks:
                if task not in mcp and task not in registry:
                    recs.append(
                        {
                            "type": "cli_anything_harness",
                            "tool": tool_name,
                            "tool_path": path,
                            "capability": task,
                            "value": (
                                f"structured HERMES interface for {tool_name} {task} "
                                "without MCP"
                            ),
                            "approval_required": True,
                        }
                    )

        return recs
