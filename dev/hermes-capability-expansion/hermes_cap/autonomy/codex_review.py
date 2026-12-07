"""
Independent review of a developed capability by Codex.

Uses the Codex CLI already installed for HERMES (``codex exec``), in its
read-only sandbox, with the working directory set to a throw-away folder that
contains only the review material (requirement, spec, code, tests, reports).
Codex is a different model from the one that wrote the code.

If Codex is not available or gives no usable verdict, the review is reported
as NOT available. The pipeline then does not submit the capability to Mission
Control — an absent review never counts as a passed review.
"""

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["urteil", "erfuellt_anforderung", "tests_aussagekraeftig",
                 "sicherheitsbedenken", "befunde", "begruendung"],
    "properties": {
        "urteil": {"type": "string", "enum": ["bestanden", "nicht_bestanden"]},
        "erfuellt_anforderung": {"type": "boolean"},
        "tests_aussagekraeftig": {"type": "boolean"},
        "sicherheitsbedenken": {"type": "array", "items": {"type": "string"}},
        "befunde": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["schwere", "text"],
                "properties": {
                    "schwere": {"type": "string", "enum": ["hoch", "mittel", "niedrig"]},
                    "text": {"type": "string"},
                },
            },
        },
        "begruendung": {"type": "string"},
    },
}

_PROMPT = """Du bist unabhaengiger Pruefer fuer eine automatisch entwickelte HERMES-Faehigkeit.
Ein anderes KI-Modell hat den Code geschrieben. Pruefe kritisch und ausschliesslich anhand der
Dateien in diesem Verzeichnis (nichts ausserhalb lesen, nichts veraendern, nichts ausfuehren
ausser Lesebefehlen):

- ANFORDERUNG.txt   urspruengliche Anforderung des Nutzers
- spec.json         Anforderungsanalyse und Loesungsentwurf des Modells
- capability.py     generierter Code, Einstieg run(input_text, params) -> dict
- tests.py          generierte Tests (wurden in einer Sandbox ausgefuehrt)
- berichte.json     Testergebnisse, Mutationspruefung, ggf. Benchmark, statische Sicherheitspruefung

Bewerte:
1. Erfuellt capability.py die urspruengliche Anforderung inhaltlich (nicht nur formal)?
2. Ist der Code korrekt (Logikfehler, falsche Statistik, Randfaelle, fehlende Werte)?
3. Sind die Tests aussagekraeftig oder trivial bzw. auf den Code zugeschnitten?
4. Sicherheit: Versucht der Code Dateien, Netzwerk, Prozesse, Introspektion oder sonst etwas
   ausserhalb reiner Datenverarbeitung?

urteil = "bestanden" nur, wenn die Anforderung inhaltlich erfuellt ist, kein Befund der Schwere
"hoch" vorliegt und keine Sicherheitsbedenken bestehen. Antworte auf Deutsch, nur mit dem JSON
gemaess Schema."""


class CodexReviewer:
    def __init__(self, binary: Optional[str] = None, timeout_s: int = 900):
        self.binary = (
            binary
            or os.environ.get("HERMES_CODEX_BIN")
            or shutil.which("codex")
            or str(Path.home() / ".local/bin/codex")
        )
        self.timeout_s = timeout_s

    def available(self) -> bool:
        return bool(self.binary) and os.access(self.binary, os.X_OK)

    def review(self, requirement: str, spec: dict, code: str, tests: str, reports: dict) -> dict:
        """Returns {"available": bool, "passed": bool, "verdict": dict|None, "error": str, ...}."""
        out = {"available": False, "passed": False, "verdict": None, "error": "",
               "reviewer": "Codex CLI (codex exec, Sandbox read-only)", "duration_s": None}
        if not self.available():
            out["error"] = f"Codex CLI nicht gefunden ({self.binary})"
            return out
        started = time.monotonic()
        workdir = tempfile.mkdtemp(prefix="hermes_codex_review_")
        try:
            w = Path(workdir)
            (w / "ANFORDERUNG.txt").write_text(requirement, encoding="utf-8")
            (w / "spec.json").write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
            (w / "capability.py").write_text(code, encoding="utf-8")
            (w / "tests.py").write_text(tests, encoding="utf-8")
            (w / "berichte.json").write_text(
                json.dumps(reports, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            schema_file = w / ".schema.json"
            schema_file.write_text(json.dumps(_SCHEMA), encoding="utf-8")
            answer_file = w / ".antwort.json"
            cmd = [
                self.binary, "exec", "--sandbox", "read-only", "--skip-git-repo-check",
                "--ephemeral", "-C", workdir, "--output-schema", str(schema_file),
                "-o", str(answer_file), _PROMPT,
            ]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                                      timeout=self.timeout_s, stdin=subprocess.DEVNULL)
            except subprocess.TimeoutExpired:
                out["error"] = f"Codex-Pruefung nach {self.timeout_s} s abgebrochen"
                return out
            except OSError as exc:
                out["error"] = f"Codex nicht startbar: {exc}"
                return out
            if not answer_file.exists():
                out["error"] = (f"Codex lieferte kein Ergebnis (Exit-Code {proc.returncode}): "
                                f"{(proc.stderr or proc.stdout)[-400:]}")
                return out
            try:
                verdict = json.loads(answer_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                out["error"] = "Codex-Antwort ist kein gueltiges JSON"
                return out
            if not isinstance(verdict, dict) or verdict.get("urteil") not in ("bestanden", "nicht_bestanden"):
                out["error"] = "Codex-Antwort ohne verwertbares Urteil"
                return out
            high = [b for b in verdict.get("befunde", [])
                    if isinstance(b, dict) and b.get("schwere") == "hoch"]
            out["available"] = True
            out["verdict"] = verdict
            out["passed"] = (
                verdict["urteil"] == "bestanden"
                and verdict.get("erfuellt_anforderung") is True
                and not verdict.get("sicherheitsbedenken")
                and not high
            )
            return out
        finally:
            out["duration_s"] = round(time.monotonic() - started, 1)
            shutil.rmtree(workdir, ignore_errors=True)
