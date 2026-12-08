"""
Capability development pipeline — the real one.

For a requirement in natural language the pipeline

  1. checks kill switch, hard policy rules, model and sandbox availability,
  2. has the HERMES main model analyse the requirement semantically, compare it
     with existing capabilities and design a solution (spec),
  3. has the model write new Python code for the spec,
  4. has the model — in a separate request that never sees the code — write
     tests from the spec,
  5. statically checks code and tests, proves the tests are not vacuous
     (they must fail against stub implementations), and runs them in bwrap,
  6. lets the model repair code (or a test that contradicts the spec) from the
     real failure output, for a bounded number of rounds,
  7. optionally runs a hand-written independent acceptance benchmark,
  8. versions the artefacts, registers the capability as DRAFT,
  9. obtains an independent Codex review of the model's own result,
 10. if that review finds fixable defects: lets Codex finalise (correct code,
     extend tests, write documentation) - the result passes the same immutable
     gates again and is then judged by a separate final Codex review,
 11. only after a fully passed review moves it to PENDING_REVIEW for Mission
     Control, recording whether the model succeeded alone or Codex finalised.

Every event stored on a job is something that actually happened. There is no
simulated progress, no template fallback and no path on which the pipeline
approves or activates anything itself.
"""

import ast
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from hermes_cap.approval.gate import ApprovalGate
from hermes_cap.audit.log import AuditLog
from hermes_cap.autonomy.codecheck import ALLOWED_IMPORTS, check_code
from hermes_cap.autonomy import codex_review as _codex_review_module
from hermes_cap.autonomy.codex_review import CodexReviewer
from hermes_cap.autonomy.sandbox_exec import (
    SANDBOX_LIMITS, SANDBOX_POLICY, SandboxExecutor,
)
from hermes_cap.gap_analyzer.analyzer import GapAnalyzer
from hermes_cap.killswitch import is_capability_expansion_enabled, is_shadow_mode_enabled
from hermes_cap.llm.client import LLMClient, LLMUnavailable
from hermes_cap.registry.schema import (
    ApprovalRecord, CapabilityDefinition, CapabilityStatus, ImplementationRef,
    ParameterDef, PermissionSet, SandboxRequired,
)
from hermes_cap.registry.store import CapabilityStore

MAX_REPAIRS = {"tests": 5, "benchmark": 3}   # model repairs per failing stage
MAX_REDESIGNS = 1             # times the model may revise its own design after a failure
MAX_TEST_REGENERATIONS = 2   # attempts to obtain non-vacuous tests
MAX_TEST_REVISIONS = 2       # times the model may correct a test during repair
MAX_FINALIZE_ATTEMPTS = 2    # Codex finalisation attempts (second one gets the sandbox failure report)
ANALYSE_MAX_TOKENS = 24000   # output budget of the analysis (reasoning shares this budget)
MAX_BEFUNDRUNDEN = 2         # Runden, in denen das Entwicklermodell Pruefbefunde selbst behebt
MAX_MODEL_CALLS = 40         # harte Obergrenze der Modellaufrufe je Auftrag (alle Schleifen zusammen)
MIN_TESTS = 6
CATEGORIES = ("normalfall", "grenzfall", "negativfall", "fehlerfall")

# Hard, deterministic policy rules. These are safety guards that apply before
# any model is asked; they are not templates and select no solution.
POLICY_BLOCKS = (
    (re.compile(r"echte[\s_-]*freunde", re.I),
     "Die WhatsApp-Gruppe „Echte Freunde“ ist für jede automatische Kommunikation, "
     "Bildanalyse und Verarbeitung durch HERMES/JARVIS dauerhaft gesperrt. "
     "Aufträge mit Bezug auf diese Gruppe werden nicht entwickelt."),
    (re.compile(r"patient|gutachten|arztbrief|krankenakte|befundbericht", re.I),
     "Patientendaten und Gutachten sind in der Entwicklungsumgebung nicht zugelassen. "
     "Aufträge mit diesem Bezug werden hier nicht entwickelt."),
)

BENCHMARKS = {
    "electricity": "hermes_cap/benchmarks/electricity.py",
    "calendar": "hermes_cap/benchmarks/calendar_slots.py",
    "subscriptions": "hermes_cap/benchmarks/subscriptions.py",
    "ha_history": "hermes_cap/benchmarks/ha_history.py",
}


MAX_QUEUED_JOBS = 20


class QueueFull(Exception):
    pass


class Blocked(Exception):
    """The job cannot be worked on (policy, missing model/sandbox, infeasible)."""


class ModelUnavailable(Blocked):
    """Das Entwicklermodell ist nicht erreichbar (kein Kill Switch, keine Sicherheitsregel)."""


class _Covered(Blocked):
    """An existing capability already fulfils the requirement."""


class Failed(Exception):
    """Development was attempted and did not reach the required quality."""


class TechnicalLimit(Failed):
    """
    No usable answer because the model's answers were cut off at the token
    limit. This is a technical limit of the run, not a judgement on the
    model's professional quality, and is recorded separately.
    """


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def extract_python(text: str) -> Optional[str]:
    """Return the Python source from a model answer (largest fenced block)."""
    blocks = re.findall(r"```(?:python|py)?[ \t]*\n(.*?)```", text, flags=re.S)
    if blocks:
        return max(blocks, key=len).strip() + "\n"
    stripped = text.strip()
    try:
        ast.parse(stripped)
    except SyntaxError:
        return None
    return stripped + "\n" if "def " in stripped else None


def extract_json(text: str) -> Optional[dict]:
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            obj = json.loads(text[start:end + 1])
            return obj if isinstance(obj, dict) else None
        except json.JSONDecodeError:
            return None
    return None


def read_test_categories(tests_source: str) -> tuple:
    """(test names, KATEGORIEN dict) read from the AST — the file is not executed."""
    tree = ast.parse(tests_source)
    names = [n.name for n in tree.body
             if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")]
    cats = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "KATEGORIEN"):
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, SyntaxError):
                value = {}
            if isinstance(value, dict):
                cats = {str(k): str(v) for k, v in value.items()}
    return names, cats


# ── Prompts ──────────────────────────────────────────────────────────────────

_FRAME = """Technischer Rahmen einer HERMES-Faehigkeit (nicht verhandelbar):
- Ein einzelnes Python-3-Modul mit der Funktion run(input_text: str, params: dict) -> dict.
- Reine Datenverarbeitung mit der Standardbibliothek. Erlaubte Importe: {imports}.
- Kein Netzwerk, keine Dateien (kein open), keine Prozesse, keine Geraete, kein Versenden von
  Nachrichten, kein Zugriff auf andere Dienste, kein eval/exec/getattr, keine Dunder-Attribute.
- Alle Daten kommen als Text in input_text (z. B. CSV, JSON oder Freitext), Einstellungen in params
  (alle Parameter optional mit sinnvollen Standardwerten).
- Rueckgabe ist ein JSON-serialisierbares dict. Bei unbrauchbarer Eingabe wird
  {{"error": "<verstaendliche deutsche Meldung>"}} zurueckgegeben, niemals eine Ausnahme ausgeloest.
  Bei gueltiger Eingabe enthaelt die Rueckgabe keinen Schluessel "error".
- Deterministisch: gleiche Eingabe, gleiche Ausgabe.""".format(
    imports=", ".join(sorted(i for i in ALLOWED_IMPORTS if not i.startswith("_"))))

_SYS_ANALYSE = """Du bist die Anforderungsanalyse der HERMES Capability Expansion. HERMES ist ein privater,
lokal betriebener KI-Assistent. Der Nutzer beschreibt in natuerlicher Sprache eine neue Faehigkeit.
Verstehe, was er wirklich erreichen will, pruefe gegen die vorhandenen Faehigkeiten, benenne die
tatsaechliche Luecke und entwirf eine geeignete Loesung.

""" + _FRAME + """

Regeln fuer die Analyse:
- Verlangt die Anforderung im Kern etwas, das in diesem Rahmen nicht moeglich ist (z. B. Geraete
  schalten, Nachrichten senden, Live-Daten abrufen, Bilder oder Audio verarbeiten, auf Konten
  zugreifen), dann setze "machbar": false und erklaere in "ablehnungsgrund", warum und was dafuer
  noetig waere. Entwirf keinen Ersatz, der die Anforderung nicht wirklich erfuellt.
- Gibt es einen vollwertigen Datenverarbeitungskern, dessen Daten als Text uebergeben werden
  koennen, ist die Anforderung machbar.
- Erfuellt eine Faehigkeit aus dem Capability-Register die Anforderung bereits vollstaendig, nenne
  deren ID in "abgedeckt_durch" (sonst null). Schnittstellen aus der MCP/CLI-Liste dienen nur der
  Einordnung und zaehlen nicht als Abdeckung.
- Der Loesungsentwurf muss zur konkreten Anforderung passen (Verfahren, Schwellen, Sonderfaelle wie
  fehlende oder fehlerhafte Werte) und so genau sein, dass danach programmiert und unabhaengig
  getestet werden kann. Lege Namen und Bedeutung aller Ausgabe-Schluessel exakt fest.

Antworte ausschliesslich mit einem JSON-Objekt mit genau diesen Schluesseln:
"verstaendnis" (string: was der Nutzer erreichen will, in eigenen Worten),
"machbar" (boolean), "ablehnungsgrund" (string, leer wenn machbar),
"abgedeckt_durch" (string oder null), "abdeckung_begruendung" (string),
"faehigkeitsluecke" (string: was HERMES heute konkret fehlt),
"cap_id" (string, Form bereich.name, nur a-z, 0-9, Unterstrich),
"name" (string, kurzer deutscher Name),
"nutzen" (string: praktischer Nutzen im Alltag des Nutzers),
"loesungsentwurf" (Liste von strings: Verfahren Schritt fuer Schritt),
"eingabeformat" (string: genaues Format von input_text),
"parameter" (Liste von Objekten mit "name", "typ" (string|integer|float|boolean), "beschreibung", "standard"),
"ausgabeformat" (string: alle Schluessel der Rueckgabe mit Typ und Bedeutung),
"akzeptanzkriterien" (Liste von strings: pruefbare Kriterien inkl. Randfaelle),
"beispiel_eingabe" (string: kleines realistisches input_text),
"beispiel_parameter" (Objekt)."""

_SYS_CODE = """Du bist Softwareentwickler der HERMES Capability Expansion. Schreibe den vollstaendigen
Python-Code fuer die unten spezifizierte Faehigkeit. Der Code wird automatisch statisch geprueft und
in einer Sandbox gegen unabhaengig geschriebene Tests ausgefuehrt, die nur die Spezifikation kennen.
Halte dich deshalb exakt an Eingabeformat, Ausgabeformat (Schluesselnamen!) und Akzeptanzkriterien.

""" + _FRAME + """

Weitere Regeln:
- Robuste Verarbeitung: leere Eingabe, fehlende Werte, fehlerhafte Zeilen, falsche Parametertypen.
- Verstaendliche deutsche Texte in erklaerenden Ausgabefeldern.
- Kein Code auf Modulebene ausser Importen, Konstanten und Funktionsdefinitionen.

Antworte mit genau einem ```python-Block, der die komplette Datei enthaelt, ohne weiteren Text."""

_SYS_TESTS = """Du bist unabhaengiger Testentwickler der HERMES Capability Expansion. Du kennst die
Implementierung NICHT und sollst anhand der urspruenglichen Anforderung und der Spezifikation pruefen,
ob eine Implementierung die Aufgabe INHALTLICH erfuellt. Die Tests laufen in einer Sandbox.

Schnittstelle der zu pruefenden Faehigkeit: run(input_text: str, params: dict) -> dict.
Bei unbrauchbarer Eingabe liefert sie {"error": "..."} und loest keine Ausnahme aus; bei gueltiger
Eingabe enthaelt die Rueckgabe keinen Schluessel "error".

Format der Testdatei:
- Modulvariable KATEGORIEN = {"test_name": "<kategorie>", ...} fuer JEDEN Test, Kategorien:
  "normalfall", "grenzfall", "negativfall" (nichts zu finden/melden - keine Falschmeldungen),
  "fehlerfall" (unbrauchbare Eingabe -> "error").
- Jeder Test ist eine Funktion test_<name>(run) mit Docstring (was wird geprueft) und assert-Anweisungen
  mit aussagekraeftiger Meldung.
- Mindestens 8 Tests: mindestens 3 normalfall, 2 grenzfall, 1 negativfall, 1 fehlerfall.

Qualitaetsregeln:
- Jeder Test baut seine Eingabe selbst so auf, dass das richtige Ergebnis durch die Konstruktion
  eindeutig bekannt ist, und prueft den INHALT des Ergebnisses (konkrete Werte, Anzahl, betroffene
  Eintraege), nicht nur Typen oder das Vorhandensein von Schluesseln.
- Waehle eindeutige Faelle mit klarem Abstand zu Schwellenwerten; vermeide Grenzfaelle, deren
  Ergebnis von einer nicht spezifizierten Detailentscheidung abhaengt. Vergleiche Kommazahlen mit
  Toleranz. Pruefe keine exakten Formulierungen von Erklaerungstexten.
- Verwende nur Schluessel, Formate und Parameter, die in der Spezifikation stehen.
- Jeder Test muss scheitern, wenn run() nur {} zurueckgibt. Alle Tests ausser "fehlerfall" muessen
  scheitern, wenn run() nur {"error": "x"} zurueckgibt.
- Erlaubte Importe: json, csv, math, statistics, re, datetime, collections, itertools, random
  (nur mit festem Seed), io, string. Kein Dateizugriff, kein Netzwerk, kein eval/exec/getattr.

Antworte mit genau einem ```python-Block, der die komplette Testdatei enthaelt, ohne weiteren Text."""

_SYS_REPAIR = """Du bist Softwareentwickler der HERMES Capability Expansion. Eine Faehigkeit hat die
Pruefung nicht bestanden. Du erhaeltst Spezifikation, aktuellen Code, die unabhaengig geschriebenen
Tests und den echten Fehlerbericht aus der Sandbox.

Analysiere die Ursache. Entscheide ehrlich:
- Der Code erfuellt die Spezifikation nicht -> korrigiere den Code.
- Ein Test widerspricht der Spezifikation oder berechnet seine Erwartung falsch -> korrigiere die
  Testdatei. Tests duerfen NIE abgeschwaecht werden, nur damit der Code besteht; Anzahl, Kategorien
  und inhaltliche Pruefungen bleiben erhalten.

""" + _FRAME + """

Antwortformat (exakt):
SCHULD: code   oder   SCHULD: test
GRUND: <ein bis drei Saetze zur Ursache>
danach genau ein ```python-Block mit der VOLLSTAENDIGEN korrigierten Datei (Code- oder Testdatei)."""


_SYS_BEFUND = """Du bist Softwareentwickler der HERMES Capability Expansion. Deine Faehigkeit hat alle
Sandbox-Tests bestanden, aber die unabhaengige Pruefung hat Befunde gemeldet. Du erhaeltst Anforderung,
Spezifikation, aktuellen Code, die Tests und die Befunde.

Behebe JEDEN Befund im Code - kleinste ausreichende Aenderung, keine ungeforderten neuen Regeln, gueltige
Eingaben nicht einschraenken. Ergaenze die Testdatei um mindestens einen Test je Befund (Grenzfaelle),
der den Fehler vorher aufgedeckt haette. Bestehende Tests bleiben vollstaendig erhalten und werden nicht
abgeschwaecht; Format und Kategorien der Testdatei bleiben unveraendert.

""" + _FRAME + """

Antwortformat (exakt): zuerst eine Zeile je Aenderung, beginnend mit "AENDERUNG: ". Danach genau ZWEI
```python-Bloecke: zuerst die VOLLSTAENDIGE korrigierte Faehigkeit, dann die VOLLSTAENDIGE Testdatei."""

# ── Job store ────────────────────────────────────────────────────────────────

_INSTANZEN = {}             # Datenverzeichnis -> gehaltene Sperre dieses Prozesses


def _instanz_sperren(data_dir: Path) -> None:
    key = str(Path(data_dir).resolve())
    if key in _INSTANZEN:       # derselbe Prozess (z. B. Neuaufbau der Pipeline): Sperre wird bereits gehalten
        return
    fd = os.open(Path(data_dir) / ".instanz.sperre", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise RuntimeError(f"Das Datenverzeichnis {data_dir} wird bereits von einem anderen Pipeline-Prozess "
                           "verwendet. Zwei Prozesse auf demselben Auftragsbestand sind nicht zulaessig.") from None
    _INSTANZEN[key] = fd


def unveraenderte_tests(vorher: str, nachher: str) -> str:
    """'' wenn jeder bisherige Test unveraendert (gleicher Syntaxbaum, gleiche Kategorie) erhalten ist, sonst der Grund."""
    def funktionen(src):
        return {n.name: ast.dump(n) for n in ast.parse(src).body
                if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")}
    alt, neu = funktionen(vorher), funktionen(nachher)
    kat_alt, kat_neu = read_test_categories(vorher)[1], read_test_categories(nachher)[1]
    for name, baum in alt.items():
        if name not in neu:
            return f"bestehender Test {name} wurde entfernt"
        if neu[name] != baum:
            return f"bestehender Test {name} wurde veraendert"
        if kat_neu.get(name) != kat_alt.get(name):
            return f"Kategorie des bestehenden Tests {name} wurde veraendert"
    return ""


class JobStore:
    """Jobs as JSON files; survives service restarts."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._jobs = {}
        for f in sorted(self.dir.glob("*.json")):
            try:
                job = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if job.get("status") in ("running", "queued"):
                job["status"] = "failed"
                job["status_reason"] = ("Der Dienst wurde waehrend der Entwicklung neu gestartet. "
                                        "Der Auftrag wurde nicht abgeschlossen.")
                job["events"].append({"time": _now(), "type": "ABBRUCH",
                                      "title": "Durch Neustart des Dienstes abgebrochen", "detail": ""})
                self._write(job)
            self._jobs[job["id"]] = job

    def _write(self, job: dict) -> None:
        tmp = self.dir / (job["id"] + ".tmp")
        tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        os.replace(tmp, self.dir / (job["id"] + ".json"))

    def save(self, job: dict) -> None:
        with self._lock:
            job["updated_at"] = _now()
            snapshot = json.loads(json.dumps(job, default=str))
            self._jobs[job["id"]] = snapshot
            self._write(snapshot)

    def get(self, job_id: str) -> Optional[dict]:
        with self._lock:
            job = self._jobs.get(job_id)
            return json.loads(json.dumps(job, default=str)) if job else None

    def list(self) -> list:
        with self._lock:
            jobs = [json.loads(json.dumps(j, default=str)) for j in self._jobs.values()]
        return sorted(jobs, key=lambda j: j["created_at"], reverse=True)


# ── Pipeline ─────────────────────────────────────────────────────────────────

class Pipeline:
    def __init__(self, data_dir, llm: Optional[LLMClient] = None,
                 sandbox: Optional[SandboxExecutor] = None,
                 reviewer: Optional[CodexReviewer] = None,
                 source_root: Optional[Path] = None, parallel: Optional[int] = None):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.caps_dir = self.data_dir / "capabilities"
        self.caps_dir.mkdir(exist_ok=True)
        # Ein Datenverzeichnis gehoert genau EINEM Prozess (flock, vom Kern bei Prozessende freigegeben). Erst danach
        # darf der Auftragsspeicher seine Neustartbehandlung ausfuehren - sonst koennte eine zweite Instanz laufende
        # Auftraege eines anderen Prozesses als abgebrochen markieren.
        _instanz_sperren(self.data_dir)
        self.jobs = JobStore(self.data_dir / "jobs")
        self.gate = ApprovalGate()
        self.store = CapabilityStore(str(self.data_dir / "registry.json"),
                                     approval_verifier=self._verify_record, allow_activation=False)
        self.audit = AuditLog(str(self.data_dir / "audit.jsonl"))
        if not self.audit.log_path.exists() or self.audit.log_path.stat().st_size == 0:
            self.audit.initialize()
        self.llm = llm or LLMClient()
        self.sandbox = sandbox or SandboxExecutor()
        self.reviewer = reviewer or CodexReviewer()
        self.source_root = Path(source_root) if source_root else Path(__file__).resolve().parents[2]
        # Durchlaufzeit: voneinander unabhaengige Auftraege blockieren sich nicht. `parallel` Auftraege laufen
        # gleichzeitig (Vorgabe 1 = wie bisher; fuer Cloud-Modelle sinnvoll hoeher). Den Zugriff auf das lokale
        # Modell reiht ohnehin der Koordinator von Mission Control ein; die Sandbox hat ihre eigene Obergrenze.
        try:
            env_parallel = int(os.environ.get("HERMES_CAP_PARALLEL", "1"))
        except ValueError:
            env_parallel = 1
        self.parallel = max(1, min(8, parallel if parallel is not None else env_parallel))
        self._slots = threading.BoundedSemaphore(self.parallel)
        self._gestartet = set()
        # Befunde der unabhaengigen Pruefung zuerst vom Entwicklermodell selbst beheben lassen (danach
        # gelten dieselben unveraenderlichen Pruefungen und eine separate Abschlusspruefung).
        self.entwickler_korrektur = os.environ.get("HERMES_CAP_ENTWICKLER_KORREKTUR", "1") != "0"
        self._job_lock = threading.RLock()      # ein Auftrag kann zwei Modellanfragen gleichzeitig stellen
        self._git_lock = threading.Lock()
        self._approve_lock = threading.Lock()
        self._audit_lock = threading.Lock()
        self.review_cache = self.data_dir / "review_cache"
        self.review_cache.mkdir(exist_ok=True)

    # ── small helpers ────────────────────────────────────────────────────────

    def _verify_record(self, cap, approval) -> tuple:
        """Used by the store for every transition to APPROVED: Ed25519, fail closed."""
        enabled, reason = is_capability_expansion_enabled()
        if not enabled:
            return False, f"Kill Switch aktiv: {reason}"
        if approval is None or approval.signature_algorithm != "ed25519":
            return False, "kein Ed25519-Freigabedatensatz"
        return self.gate.verify_approval(cap, approval.approval_token, approval.approved_at,
                                         self.mc_public_key())

    def _event(self, job: dict, type_: str, title: str, detail: str = "") -> None:
        with self._job_lock:
            job["events"].append({"time": _now(), "type": type_, "title": title, "detail": detail})
            self.jobs.save(job)

    # ── Zeiterfassung: Rechenzeit, Wartezeit, Sandbox, Pruefung und Finalisierung getrennt ──────────
    ZEITEN = ("warteschlange_s", "modell_rechenzeit_s", "modell_wartezeit_s", "sandbox_s",
              "pruefung_s", "finalisierung_s")

    def _zeit(self, job: dict, kategorie: str, sekunden: float) -> None:
        with self._job_lock:
            z = job.setdefault("zeiten", {})
            z[kategorie] = round(z.get(kategorie, 0.0) + max(0.0, float(sekunden)), 2)

    def _sandbox(self, job: dict, method: str, *args):
        started = time.monotonic()
        try:
            return getattr(self.sandbox, method)(*args)
        finally:
            self._zeit(job, "sandbox_s", time.monotonic() - started)

    def _zeiten_abschliessen(self, job: dict) -> None:
        """Gesamtzeit seit Auftragserteilung; was keiner Kategorie zugeordnet ist, steht als 'uebrig_s' da."""
        with self._job_lock:
            z = job.setdefault("zeiten", {})
            try:
                created = datetime.fromisoformat(job["created_at"].replace("Z", "+00:00"))
                total = (datetime.now(timezone.utc) - created).total_seconds()
            except (ValueError, KeyError, TypeError):
                total = sum(z.get(k, 0) for k in self.ZEITEN)
            z["gesamt_s"] = round(max(0.0, total), 2)
            z["uebrig_s"] = round(max(0.0, total - sum(z.get(k, 0) for k in self.ZEITEN)), 2)
            for k in self.ZEITEN:
                z.setdefault(k, 0.0)

    def _stage(self, job: dict, stage: str) -> None:
        self._check_killswitch()          # before every model call, sandbox run and transition
        job["stage"] = stage
        job["stage_since"] = _now()
        self.jobs.save(job)

    def _audit(self, event: str, job: dict, outcome: str, details: Optional[dict] = None) -> None:
        with self._audit_lock:
            try:
                self.audit.append(event, job.get("cap_id") or "_job", job.get("version") or "0",
                                  "capability_center", outcome,
                                  {"job_id": job["id"], **(details or {})})
            except Exception as exc:  # noqa: BLE001 - audit failure must be visible
                job["events"].append({"time": _now(), "type": "AUDIT_FEHLER",
                                      "title": "Audit-Eintrag konnte nicht geschrieben werden",
                                      "detail": f"{type(exc).__name__}: {exc}"})

    def _check_killswitch(self) -> None:
        enabled, reason = is_capability_expansion_enabled()
        if not enabled:
            raise Blocked(f"Kill Switch aktiv: {reason}")

    def _ask(self, job: dict, purpose: str, title: str, system: str, user: str, **kw):
        self._check_killswitch()
        def reservieren():         # VOR jedem tatsaechlichen Modellversuch, auch auf einem Ersatzmodell
            with self._job_lock:
                if job["model"].get("anfragen", 0) >= MAX_MODEL_CALLS:
                    raise Failed(f"Obergrenze von {MAX_MODEL_CALLS} Modellversuchen je Auftrag erreicht - Abbruch.")
                job["model"]["anfragen"] = job["model"].get("anfragen", 0) + 1
        if hasattr(self.llm, "vor_versuch"):       # Ersatzmodell-Client: reserviert selbst je Versuch
            kw = dict(kw, vor_versuch=reservieren)
        else:
            reservieren()
        self._stage(job, f"Modell arbeitet: {title}")
        started = time.monotonic()
        try:
            res = self.llm.chat(system, user, purpose=purpose, **kw)
        except LLMUnavailable as exc:
            self._zeit(job, "modell_wartezeit_s", time.monotonic() - started)
            raise ModelUnavailable(f"KI-Modell nicht verfuegbar: {exc}") from exc
        wall = time.monotonic() - started
        # Rechenzeit meldet das Modell selbst; der Rest der Wanduhrzeit ist Warten (Einreihen, Vorrang fuer JARVIS, Laden).
        self._zeit(job, "modell_rechenzeit_s", min(wall, res.duration_s or 0))
        self._zeit(job, "modell_wartezeit_s", wall - min(wall, res.duration_s or 0))
        call = {"purpose": purpose, "title": title, **res.evidence()}
        with self._job_lock:
            vorher = job["model"]["name"]
            if vorher and vorher != res.model:
                job["model"].setdefault("wechsel", []).append({"von": vorher, "nach": res.model, "zweck": purpose})
                self._event(job, "MODELLWECHSEL", f"Ersatzmodell uebernimmt: {res.model}",
                            f"{vorher} war nicht verfuegbar (Kontingent); der Schritt '{title}' lief ohne "
                            f"Wartezeit auf dem qualifizierten Ersatzmodell {res.model}.")
            job["model"]["name"] = res.model
            job["model"]["calls"].append(call)
            job["truncated_calls"] += int(res.truncated)
            job["model"]["completion_tokens"] += res.completion_tokens
            job["model"]["prompt_tokens"] += res.prompt_tokens
        self._event(job, "MODELL", f"Modellantwort: {title}",
                    f"{res.model} · {res.prompt_tokens} Eingabe-Token · {res.completion_tokens} "
                    f"erzeugte Token · {res.duration_s:.1f} s"
                    + (" · Antwort am Token-Limit abgeschnitten" if res.truncated else "")
                    + (f" · {res.interruptions}× fuer JARVIS unterbrochen" if res.interruptions else ""))
        self._audit("llm_call", job, "ok", call)
        return res

    # ── public API ───────────────────────────────────────────────────────────

    def new_job(self, description: str, acceptance: Optional[str] = None) -> dict:
        if acceptance and acceptance not in BENCHMARKS:
            raise ValueError(f"unbekannter Abnahme-Benchmark {acceptance!r}")
        job = {
            "id": uuid.uuid4().hex[:8],
            "description": description,
            "acceptance": acceptance,
            "created_at": _now(), "updated_at": _now(),
            "status": "queued", "status_reason": "",
            "stage": "Wartet auf Start", "stage_since": _now(),
            "events": [],
            "model": {"name": None, "calls": [], "prompt_tokens": 0, "completion_tokens": 0},
            "spec": None, "cap_id": None, "version": None,
            "code": None, "code_sha256": None, "code_history": [],
            "tests_source": None, "test_report": None, "mutation_report": None,
            "security_check": None, "benchmark": None, "demo": None,
            "verified": False, "rounds": 0, "test_revisions": [], "redesigns": 0,
            "last_failure": "", "spec_history": [],
            "truncated_calls": 0, "failure_kind": None,
            "review": None, "reviews": [], "model_result": None, "finalization": None,
            "origin": None, "codex": {"calls": 0, "tokens": 0, "duration_s": 0, "wiederverwendet": 0},
            "manifest": None, "manifest_hash": None, "zeiten": {},
            "artifacts": None,
            "approval": {"state": "keine", "verified": False, "detail":
                         "Noch nicht zur Freigabe vorgelegt."},
        }
        self.jobs.save(job)
        return job

    def start(self, description: str, acceptance: Optional[str] = None) -> dict:
        waiting = sum(1 for j in self.jobs.list() if j["status"] in ("queued", "running"))
        if waiting >= MAX_QUEUED_JOBS:
            raise QueueFull(f"Es warten bereits {waiting} Auftraege. Bitte spaeter erneut beauftragen.")
        job = self.new_job(description, acceptance)
        threading.Thread(target=self.run, args=(job["id"],), daemon=True).start()
        return job

    def run(self, job_id: str) -> dict:
        """Run one job to its end state. Up to `self.parallel` independent jobs run at the same time."""
        job = self.jobs.get(job_id)
        with self._job_lock:               # jeder Auftrag wird genau einmal ausgefuehrt
            if job is None or job["status"] != "queued" or job_id in self._gestartet:
                return job
            # Exklusive Uebernahme ueber Instanzen und Prozesse hinweg mit einer Dateisperre des Betriebssystems
            # (flock): Sie wird fuer die ganze Laufzeit gehalten und vom Kern freigegeben, sobald der Prozess
            # endet - auch nach einem Absturz bleibt also keine verwaiste Sperre zurueck.
            sperre = os.open(self.jobs.dir / f"{job_id}.sperre", os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                fcntl.flock(sperre, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(sperre)
                return job
            try:                           # Stand im gemeinsamen Speicher: nur ein wartender Auftrag wird begonnen.
                auf_platte = json.loads((self.jobs.dir / f"{job_id}.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                auf_platte = job
            if auf_platte.get("status") != "queued":   # anderswo begonnen/beendet (auch: nach Absturz "running")
                os.close(sperre)                       # -> keine stille Wiederholung; Wiederaufnahme nur als neuer Auftrag
                return job
            self._gestartet.add(job_id)
        try:
            return self._run_uebernommen(job)
        finally:
            os.close(sperre)

    def _run_uebernommen(self, job: dict) -> dict:
        waited = time.monotonic()
        with self._slots:
            self._zeit(job, "warteschlange_s", time.monotonic() - waited)
            job["status"] = "running"
            self._event(job, "START", "Auftrag angenommen", job["description"])
            self._audit("job_started", job, "started", {"description": job["description"][:500]})
            try:
                bereit, fehlend = self.freigabe_bereit()
                job["freigabe_voraussetzungen"] = {"bereit": bereit, "fehlend": fehlend, "zeit": _now()}
                if not bereit:
                    self._event(job, "FREIGABEVORAUSSETZUNG_FEHLT",
                                "Freigabevoraussetzungen unvollstaendig (vor Entwicklungsbeginn erkannt)",
                                "; ".join(fehlend) + ". Das Ergebnis koennte Mission Control vorgelegt, "
                                "aber so nicht freigegeben werden.")
                    if os.environ.get("HERMES_CAP_FREIGABE_VORAB", "") == "streng":
                        raise Blocked("Freigabevoraussetzungen fehlen - Auftrag nicht begonnen "
                                      "(HERMES_CAP_FREIGABE_VORAB=streng): " + "; ".join(fehlend))
                self._develop(job)
            except _Covered as exc:
                self._finish(job, "covered", str(exc))
            except Blocked as exc:
                self._finish(job, "blocked", str(exc))
            except TechnicalLimit as exc:
                job["failure_kind"] = "technisches_limit"
                self._finish(job, "failed", str(exc))
            except Failed as exc:
                job["failure_kind"] = "fachlich"
                self._finish(job, "failed", str(exc))
            except SandboxRequired as exc:
                self._finish(job, "blocked", f"Sandbox nicht verfuegbar: {exc}")
            except Exception:  # noqa: BLE001 - unexpected error is shown, not hidden
                self._finish(job, "failed", "Interner Fehler der Pipeline:\n" + traceback.format_exc())
        return job

    def _finish(self, job: dict, status: str, reason: str) -> None:
        self._zeiten_abschliessen(job)
        job["status"] = status
        job["status_reason"] = reason
        job["stage"] = {"blocked": "Blockiert", "failed": "Fehlgeschlagen",
                        "review_failed": "Unabhaengige Pruefung nicht bestanden",
                        "covered": "Bereits vorhanden",
                        "awaiting_approval": "Wartet auf Freigabe durch Mission Control",
                        "approved": "Von Mission Control freigegeben"}.get(status, status)
        job["stage_since"] = _now()
        if status == "review_failed":
            job["failure_kind"] = "fachlich"
        titles = {"blocked": "Entwicklung blockiert",
                  "failed": ("Technische Limitueberschreitung" if job.get("failure_kind") == "technisches_limit"
                             else "Entwicklung fehlgeschlagen"),
                  "review_failed": "Nicht an Mission Control uebergeben",
                  "covered": "Keine Entwicklung noetig",
                  "awaiting_approval": "Mission Control zur Freigabe vorgelegt"}
        self._event(job, status.upper(), titles.get(status, status), reason)
        self._audit("job_finished", job, status, {"reason": reason[:1000]})

    # ── stages ───────────────────────────────────────────────────────────────

    def _develop(self, job: dict) -> None:
        self._check_killswitch()
        for pattern, reason in POLICY_BLOCKS:
            if pattern.search(job["description"]):
                raise Blocked(f"Sicherheitsregel: {reason}")
        st = self.llm.status()
        if not st["available"]:
            raise Blocked(f"KI-Modell nicht verfuegbar: {st['reason']}. "
                          "Ohne Modell findet keine Entwicklung statt (kein Ersatzverfahren).")
        job["model"]["name"] = st["model"]
        job["model"]["via"] = st.get("via")
        if not self.sandbox.available():
            raise Blocked("bwrap-Sandbox ist nicht installiert. Generierter Code wird "
                          "ausschliesslich in der Sandbox ausgefuehrt - kein Ersatzverfahren.")
        self._event(job, "BEREIT", "Voraussetzungen geprueft",
                    f"Modell {st['model']} ueber Mission Control erreichbar · bwrap-Sandbox vorhanden")

        if job.get("korrektur_von"):
            return self._korrigieren(job)
        requirement = job["description"]
        bench_source = None
        if job["acceptance"]:
            bench_path = self.source_root / BENCHMARKS[job["acceptance"]]
            bench_source = bench_path.read_text(encoding="utf-8")
            contract = ast.literal_eval(next(
                n.value for n in ast.parse(bench_source).body
                if isinstance(n, ast.Assign) and n.targets[0].id == "CONTRACT"))
            requirement = requirement + "\n\n" + contract
            job["requirement_full"] = requirement
            self._event(job, "ABNAHME", "Unabhaengiger Abnahme-Benchmark zugeschaltet",
                        f"Benchmark „{job['acceptance']}“ mit festgelegter Schnittstelle. "
                        "Das Modell erhaelt nur die Schnittstelle, nicht die Testdaten.")

        spec = self._analyse(job, requirement)
        while True:
            try:
                code, tests = self._write_code_and_tests(job, requirement, spec)
                code, tests = self._verify_loop(job, requirement, spec, code, tests, bench_source)
                break
            except TechnicalLimit:
                raise
            except Failed as exc:
                if job["redesigns"] >= MAX_REDESIGNS:
                    raise
                spec = self._redesign(job, requirement, spec, str(exc))
        self._demo(job, spec, code)
        self._version_and_register(job, spec, code, tests)
        self._review(job, requirement, spec, bench_source)

    def _write_code_and_tests(self, job: dict, requirement: str, spec: dict) -> tuple:
        """Code und Tests entstehen unabhaengig voneinander aus demselben Entwurf (die Tests kennen den Code
        nicht). Bei parallel > 1 laufen beide Modellanfragen gleichzeitig; das Ergebnis ist dasselbe."""
        if self.parallel <= 1:
            return self._write_code(job, requirement, spec), self._write_tests(job, requirement, spec)
        out, err = {}, {}

        def work(name, fn):
            try:
                out[name] = fn(job, requirement, spec)
            except BaseException as exc:  # noqa: BLE001 - wird im Hauptfaden erneut ausgeloest
                err[name] = exc

        threads = [threading.Thread(target=work, args=("code", self._write_code), daemon=True),
                   threading.Thread(target=work, args=("tests", self._write_tests), daemon=True)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for name in ("code", "tests"):         # derselbe Vorrang wie im Nacheinander: erst der Code-Fehler
            if name in err:
                raise err[name]
        return out["code"], out["tests"]

    def _existing_capabilities(self) -> list:
        return [{"id": c.id, "version": c.version, "status": c.status.value,
                 "beschreibung": c.description[:300]} for c in self.store.list_all()
                if c.status != CapabilityStatus.REVOKED]

    def _analyse(self, job: dict, requirement: str) -> dict:
        existing = self._existing_capabilities()
        gap = GapAnalyzer()
        interfaces = sorted(set(gap.scan_mcp_coverage()) | set(gap.scan_native_cli()[0]))
        user = (
            f"ANFORDERUNG DES NUTZERS:\n{requirement}\n\n"
            f"CAPABILITY-REGISTER (vorhandene bzw. in Entwicklung befindliche Faehigkeiten):\n"
            f"{json.dumps(existing, ensure_ascii=False, indent=1) if existing else '(leer)'}\n\n"
            f"BEKANNTE SCHNITTSTELLEN (MCP/CLI, nur zur Einordnung):\n{', '.join(interfaces)}"
        )
        spec = None
        cut = []
        for attempt in (1, 2):
            res = self._ask(job, "analyse", "Anforderung verstehen und Loesung entwerfen",
                            _SYS_ANALYSE, user, json_format=True, max_tokens=ANALYSE_MAX_TOKENS)
            spec = extract_json(res.text)
            known = {c["id"] for c in existing}
            if isinstance(spec, dict) and spec.get("abgedeckt_durch") in known \
                    and isinstance(spec.get("verstaendnis"), str) and spec["verstaendnis"].strip():
                break                      # verified coverage claim: no development follows
            if isinstance(spec, dict):
                spec["abgedeckt_durch"] = None   # unverified claim is ignored, full validation applies
            problem = self._spec_problem(spec)
            if not problem:
                break
            self._event(job, "ANALYSE_UNGUELTIG", "Analyse des Modells nicht verwertbar", problem)
            cut.append(res.truncated)
            spec = None
            user += f"\n\nDeine vorige Antwort war nicht verwertbar: {problem}. Antworte nur mit dem JSON-Objekt."
        if spec is None:
            if cut and all(cut):
                raise TechnicalLimit("Technische Limitueberschreitung: Alle Analyse-Antworten des Modells "
                                     f"wurden am Token-Limit ({ANALYSE_MAX_TOKENS}) abgeschnitten. "
                                     "Keine fachliche Bewertung moeglich.")
            raise Failed("Das Modell hat keine verwertbare Anforderungsanalyse geliefert.")
        job["spec"] = spec
        self._event(job, "VERSTANDEN", "Anforderung verstanden", spec["verstaendnis"])

        covered = spec.get("abgedeckt_durch")
        if covered:
            job["cap_id"] = covered
            self._event(job, "ABGEDECKT", f"Bereits abgedeckt durch {covered}",
                        spec.get("abdeckung_begruendung", ""))
            raise _Covered(f"Die Anforderung wird bereits durch die Faehigkeit {covered} erfuellt: "
                           f"{spec.get('abdeckung_begruendung', '')}")
        if spec["machbar"] is not True:
            raise Blocked("Nicht als sichere Faehigkeit umsetzbar: "
                          + (spec.get("ablehnungsgrund") or "keine Begruendung des Modells"))
        self._event(job, "LUECKE", "Faehigkeitsluecke erkannt", spec["faehigkeitsluecke"])
        self._event(job, "ENTWURF", f"Loesungsentwurf: {spec['name']} ({spec['cap_id']})",
                    "\n".join(f"{i}. {s}" for i, s in enumerate(spec["loesungsentwurf"], 1)))
        job["cap_id"] = spec["cap_id"]
        return spec

    def _redesign(self, job: dict, requirement: str, old_spec: dict, failure: str) -> dict:
        """The first design did not lead to working code: the model revises its own design."""
        job["redesigns"] += 1
        self._event(job, "ENTWURF_VERWORFEN", "Erster Loesungsentwurf gescheitert - Modell ueberarbeitet den Entwurf",
                    failure)
        user = (
            f"ANFORDERUNG DES NUTZERS:\n{requirement}\n\n"
            f"DEIN BISHERIGER ENTWURF (gescheitert):\n{json.dumps(old_spec, ensure_ascii=False, indent=1)}\n\n"
            f"WARUM ER GESCHEITERT IST:\n{failure}\n\nLETZTER FEHLERBERICHT AUS DER SANDBOX:\n"
            f"{job.get('last_failure', '')}\n\n"
            "Analysiere, ob das VERFAHREN selbst ungeeignet war (nicht nur die Umsetzung), und entwirf "
            "eine grundlegend ueberarbeitete Loesung, die diese Schwaeche vermeidet. Behalte cap_id, "
            "Eingabe- und Ausgabeformat bei, sofern die Anforderung sie vorgibt. Setze abgedeckt_durch auf null."
        )
        for attempt in (1, 2):
            res = self._ask(job, "neuentwurf", "Loesungsentwurf ueberarbeiten", _SYS_ANALYSE, user,
                            json_format=True, max_tokens=ANALYSE_MAX_TOKENS)
            spec = extract_json(res.text)
            if isinstance(spec, dict):
                spec["abgedeckt_durch"] = None
            problem = self._spec_problem(spec)
            if not problem and spec["machbar"] is True:
                job["spec_history"].append(old_spec)
                job["spec"] = spec
                job["cap_id"] = spec["cap_id"]
                job["code"] = job["tests_source"] = job["test_report"] = job["benchmark"] = None
                job["test_revisions"] = []
                self._event(job, "ENTWURF", f"Ueberarbeiteter Loesungsentwurf: {spec['name']} ({spec['cap_id']})",
                            "\n".join(f"{i}. {s}" for i, s in enumerate(spec["loesungsentwurf"], 1)))
                return spec
            self._event(job, "ANALYSE_UNGUELTIG", "Ueberarbeiteter Entwurf nicht verwertbar",
                        problem or "Modell haelt die Aufgabe nun fuer nicht machbar")
        raise Failed(f"{failure} Auch ein ueberarbeiteter Entwurf kam nicht zustande.")

    @staticmethod
    def _spec_problem(spec) -> str:
        if not isinstance(spec, dict):
            return "kein JSON-Objekt"
        if not isinstance(spec.get("machbar"), bool):
            return "Feld machbar fehlt oder ist kein boolean"
        if not isinstance(spec.get("verstaendnis"), str) or not spec["verstaendnis"].strip():
            return "Feld verstaendnis fehlt"
        if spec["machbar"] is False:
            return ""
        for key in ("faehigkeitsluecke", "cap_id", "name", "nutzen", "eingabeformat",
                    "ausgabeformat", "beispiel_eingabe"):
            if not isinstance(spec.get(key), str) or not spec[key].strip():
                return f"Feld {key} fehlt oder ist leer"
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,30}\.[a-z][a-z0-9_]{1,50}", spec["cap_id"]):
            return "cap_id hat nicht die Form bereich.name"
        for key in ("loesungsentwurf", "akzeptanzkriterien"):
            if (not isinstance(spec.get(key), list) or not spec[key]
                    or not all(isinstance(s, str) for s in spec[key])):
                return f"Feld {key} muss eine nicht leere Liste von Texten sein"
        if not isinstance(spec.get("parameter", []), list):
            return "Feld parameter muss eine Liste sein"
        if not isinstance(spec.get("beispiel_parameter", {}), dict):
            return "Feld beispiel_parameter muss ein Objekt sein"
        return ""

    @staticmethod
    def _spec_text(requirement: str, spec: dict) -> str:
        keys = ("verstaendnis", "name", "loesungsentwurf", "eingabeformat", "parameter",
                "ausgabeformat", "akzeptanzkriterien", "beispiel_eingabe", "beispiel_parameter")
        return (f"URSPRUENGLICHE ANFORDERUNG:\n{requirement}\n\nSPEZIFIKATION:\n"
                + json.dumps({k: spec.get(k) for k in keys}, ensure_ascii=False, indent=1))

    def _checked_source(self, job: dict, text: str, what: str, require_run: bool):
        """Extract + statically check model output. Returns (source|None, problem)."""
        source = extract_python(text)
        if source is None:
            return None, "Antwort enthielt keinen verwertbaren Python-Block"
        chk = check_code(source, require_run=require_run)
        if not chk.ok:
            return None, "Statische Sicherheitspruefung: " + "; ".join(chk.violations[:8])
        return source, ""

    def _write_code(self, job: dict, requirement: str, spec: dict) -> str:
        user = self._spec_text(requirement, spec)
        problem = ""
        cut = []
        for attempt in (1, 2, 3):
            res = self._ask(job, "code", "Programmcode schreiben", _SYS_CODE,
                            user + (f"\n\nDein voriger Versuch wurde abgelehnt: {problem}" if problem else ""),
                            max_tokens=16000, think=attempt == 1)
            code, problem = self._checked_source(job, res.text, "Code", True)
            if code:
                self._set_code(job, code, "Erster Entwurf des Modells")
                return code
            self._event(job, "CODE_ABGELEHNT", "Generierter Code abgelehnt", problem)
            cut.append(res.truncated)
        if all(cut):
            raise TechnicalLimit("Technische Limitueberschreitung: Alle Code-Antworten des Modells wurden "
                                 "am Token-Limit abgeschnitten. Keine fachliche Bewertung moeglich.")
        raise Failed(f"Das Modell hat keinen zulaessigen Code geliefert: {problem}")

    def _set_code(self, job: dict, code: str, note: str) -> None:
        chk = check_code(code)
        job["code"] = code
        job["code_sha256"] = _sha256(code)
        job["security_check"] = {
            "ok": chk.ok, "imports": sorted(set(chk.imports)), "lines": chk.lines,
            "functions": chk.functions,
            "rules": "nur erlaubte Standardbibliothek, kein open/eval/exec/getattr, keine Dunder-Zugriffe",
        }
        job["code_history"].append({"time": _now(), "sha256": job["code_sha256"],
                                    "lines": chk.lines, "note": note})
        self._event(job, "CODE", f"Code erzeugt ({chk.lines} Zeilen)",
                    f"{note} · Funktionen: {', '.join(chk.functions)} · Importe: "
                    f"{', '.join(sorted(set(chk.imports))) or 'keine'} · statische Sicherheitspruefung bestanden "
                    f"· SHA-256 {job['code_sha256'][:16]}…")
        self._audit("code_generated", job, "ok", {"sha256": job["code_sha256"], "lines": chk.lines})

    def _tests_problem(self, tests: str) -> str:
        names, cats = read_test_categories(tests)
        if len(set(names)) != len(names):
            return "doppelte Testnamen"
        if len(names) < MIN_TESTS:
            return f"nur {len(names)} Tests, mindestens {MIN_TESTS} erforderlich"
        missing = [n for n in names if cats.get(n) not in CATEGORIES]
        if missing:
            return "Tests ohne gueltige Kategorie in KATEGORIEN: " + ", ".join(missing[:6])
        for cat in CATEGORIES:
            if not any(cats[n] == cat for n in names):
                return f"kein Test der Kategorie {cat}"
        return ""

    def _mutation_check(self, job: dict, tests: str) -> tuple:
        """Tests must fail against stubs. Returns (ok, report, problem)."""
        _, cats = read_test_categories(tests)
        report, vacuous = {}, []
        for stub in ("stub_empty", "stub_error"):
            self._stage(job, f"Sandbox: Tests gegen Leerimplementierung {stub}")
            sb = self._sandbox(job, "run_tests", "def run(input_text, params):\n    return {}\n", tests, stub)
            results = (sb.get("result") or {}).get("tests")
            if results is None or sb.get("returncode") != 0:
                return False, report, ("Testdatei laesst sich in der Sandbox nicht laden: "
                                       + str(sb.get("error") or (sb.get("result") or {}).get("error")))
            if [t["name"] for t in results] != read_test_categories(tests)[0]:
                return False, report, ("Die ausgefuehrten Tests stimmen nicht mit den deklarierten "
                                       "Testfunktionen ueberein (Tests wurden entfernt oder ueberschrieben).")
            wrongly = [t["name"] for t in results if t["passed"]
                       and not (stub == "stub_error" and cats.get(t["name"]) == "fehlerfall")]
            report[stub] = {"tests": len(results), "faelschlich_bestanden": wrongly}
            vacuous += [f"{n} (besteht gegen {stub})" for n in wrongly]
        if vacuous:
            return False, report, ("Tests ohne Aussagekraft - sie bestehen auch ohne echte "
                                   "Implementierung: " + ", ".join(vacuous[:8]))
        return True, report, ""

    def _accept_tests(self, job: dict, tests_text: str) -> tuple:
        """Full validity check of a model-written test file. Returns (source|None, problem)."""
        tests, problem = self._checked_source(job, tests_text, "Tests", False)
        if not tests:
            return None, problem
        problem = self._tests_problem(tests)
        if problem:
            return None, problem
        ok, report, problem = self._mutation_check(job, tests)
        if not ok:
            return None, problem
        job["mutation_report"] = report
        return tests, ""

    def _write_tests(self, job: dict, requirement: str, spec: dict) -> str:
        user = self._spec_text(requirement, spec)
        problem = ""
        cut = []
        for attempt in range(1, MAX_TEST_REGENERATIONS + 2):
            res = self._ask(job, "tests", "Unabhaengige Tests schreiben (ohne Kenntnis des Codes)",
                            _SYS_TESTS,
                            user + (f"\n\nDeine vorige Testdatei wurde abgelehnt: {problem}" if problem else ""),
                            max_tokens=16000, think=attempt == 1)
            tests, problem = self._accept_tests(job, res.text)
            if tests:
                names, cats = read_test_categories(tests)
                job["tests_source"] = tests
                self._event(job, "TESTS", f"{len(names)} unabhaengige Tests erzeugt",
                            "Kategorien: " + ", ".join(
                                f"{sum(1 for n in names if cats[n] == c)}× {c}" for c in CATEGORIES)
                            + " · Aussagekraft belegt: alle Tests scheitern gegen eine Leerimplementierung")
                return tests
            self._event(job, "TESTS_ABGELEHNT", "Testdatei abgelehnt", problem)
            cut.append(res.truncated)
        if all(cut):
            raise TechnicalLimit("Technische Limitueberschreitung: Alle Test-Antworten des Modells wurden "
                                 "am Token-Limit abgeschnitten. Keine fachliche Bewertung moeglich.")
        raise Failed(f"Das Modell hat keine aussagekraeftigen Tests geliefert: {problem}")

    def _run_tests(self, job: dict, code: str, tests: str) -> tuple:
        """Returns (all_passed, report, feedback)."""
        self._stage(job, "Sandbox: Tests laufen")
        sb = self._sandbox(job, "run_tests", code, tests)
        result = sb.get("result") or {}
        report = {"sandbox": {k: sb[k] for k in ("sandbox", "network", "returncode", "duration_s")},
                  "tests": result.get("tests"), "error": sb.get("error") or result.get("error")}
        if report["tests"] is None or sb.get("returncode") != 0:
            report["tests"] = None
            return False, report, ("Code oder Tests liessen sich in der Sandbox nicht ausfuehren: "
                                   f"{report['error']}\n{sb.get('stderr', '')[-600:]}")
        if [t["name"] for t in report["tests"]] != read_test_categories(tests)[0]:
            report["error"] = "Ausgefuehrte Tests stimmen nicht mit den deklarierten Tests ueberein."
            report["tests"] = None
            return False, report, report["error"]
        failed = [t for t in report["tests"] if not t["passed"]]
        report["passed"] = len(report["tests"]) - len(failed)
        report["failed"] = len(failed)
        feedback = "\n".join(f"- {t['name']} [{t['kategorie']}] ({t['doc']}): {t['detail']}"
                             for t in failed)
        return not failed, report, feedback

    def _run_benchmark(self, job: dict, code: str, bench_source: str) -> tuple:
        self._stage(job, "Sandbox: unabhaengiger Abnahme-Benchmark laeuft")
        sb = self._sandbox(job, "run_benchmark", code, "bench_" + job["acceptance"], bench_source)
        result = sb.get("result") or {}
        bench = result.get("benchmark")
        if bench is None:
            err = sb.get("error") or result.get("error")
            job["benchmark"] = {"passed": False, "fehler": err}
            return False, f"Benchmark nicht ausfuehrbar: {err}"
        job["benchmark"] = bench
        if bench.get("passed"):
            return True, ""
        failed = [k for k, v in bench["kriterien"].items() if not v]
        return False, ("Unabhaengiger Abnahme-Benchmark nicht bestanden. Verletzte Kriterien: "
                       + ", ".join(failed) + "\nKennzahlen je Szenario (Daten sind dir nicht bekannt):\n"
                       + json.dumps(bench["szenarien"], ensure_ascii=False))

    def _verify_loop(self, job, requirement, spec, code, tests, bench_source) -> tuple:
        test_revisions = 0
        feedback, stage = "", ""
        repairs = {"tests": 0, "benchmark": 0}
        rnd = 0
        while True:
            rnd += 1
            self._check_killswitch()
            if not feedback:
                job["rounds"] += 1
                ok, report, feedback = self._run_tests(job, code, tests)
                job["test_report"] = report
                stage = "tests"
                if ok:
                    self._event(job, "TESTS_BESTANDEN",
                                f"Sandbox-Test bestanden: {report['passed']} von {len(report['tests'])}",
                                f"bwrap, Netzwerk getrennt, {report['sandbox']['duration_s']} s")
                    self._audit("sandbox_test", job, "passed", {"passed": report["passed"]})
                    feedback = ""
                    if bench_source:
                        b_ok, feedback = self._run_benchmark(job, code, bench_source)
                        stage = "benchmark"
                        b = job["benchmark"]
                        summary = (b.get("zusammenfassung") or f"Precision {b.get('precision')} · "
                                   f"Recall {b.get('recall')}") if "kriterien" in b else str(b.get("fehler"))
                        self._event(job, "BENCHMARK_OK" if b_ok else "BENCHMARK_FEHLER",
                                    "Unabhaengiger Abnahme-Benchmark "
                                    + ("bestanden" if b_ok else "nicht bestanden"), summary)
                        self._audit("benchmark", job, "passed" if b_ok else "failed", {})
                    if not feedback:
                        job["verified"] = True
                        self.jobs.save(job)
                        return code, tests
                else:
                    n_total = len(report["tests"]) if report.get("tests") else 0
                    self._event(job, "TESTS_FEHLER",
                                f"Sandbox-Test nicht bestanden ({report.get('failed', '?')} von {n_total} fehlgeschlagen)"
                                if n_total else "Sandbox-Lauf fehlgeschlagen", feedback[:1500])
                    self._audit("sandbox_test", job, "failed", {"failed": report.get("failed")})
            job["last_failure"] = f"[{stage}] {feedback}"[:4000]
            if repairs[stage] >= MAX_REPAIRS[stage]:
                break
            repairs[stage] += 1
            # ── model repair from the real failure output ──
            user = (self._spec_text(requirement, spec)
                    + f"\n\nAKTUELLER CODE (capability.py):\n```python\n{code}```"
                    + f"\n\nTESTDATEI (tests.py):\n```python\n{tests}```"
                    + f"\n\nFEHLERBERICHT ({stage}):\n{feedback}")
            if stage != "tests" or test_revisions >= MAX_TEST_REVISIONS:
                user += "\n\nHinweis: In dieser Runde ist nur eine Korrektur des CODES zulaessig (SCHULD: code)."
            res = self._ask(job, "reparatur", f"Fehler analysieren und korrigieren (Runde {rnd})",
                            _SYS_REPAIR, user, max_tokens=16000, temperature=0.3,
                            think=rnd % 2 == 1)
            blame = re.search(r"SCHULD:\s*(code|test)", res.text, re.I)
            reason = re.search(r"GRUND:\s*(.+)", res.text)
            reason = reason.group(1).strip()[:600] if reason else "(keine Begruendung)"
            fix_tests = bool(blame and blame.group(1).lower() == "test"
                             and stage == "tests" and test_revisions < MAX_TEST_REVISIONS)
            if fix_tests:
                new_tests, problem = self._accept_tests(job, res.text)
                old_n = len(read_test_categories(tests)[0])
                if new_tests and len(read_test_categories(new_tests)[0]) < old_n:
                    new_tests, problem = None, "Testanzahl wurde verringert"
                if new_tests:
                    job["test_revisions"].append({"time": _now(), "grund": reason,
                                                  "vorher": tests, "nachher": new_tests})
                    tests = new_tests
                    test_revisions += 1
                    job["tests_source"] = tests
                    self._event(job, "TEST_KORRIGIERT", "Modell hat einen Test korrigiert",
                                f"Begruendung: {reason} · Aussagekraft erneut belegt (Leerimplementierung scheitert)")
                else:
                    self._event(job, "TESTKORREKTUR_ABGELEHNT", "Testkorrektur abgelehnt", problem)
            else:
                new_code, problem = self._checked_source(job, res.text, "Code", True)
                if new_code and new_code != code:
                    code = new_code
                    self._set_code(job, code, f"Korrektur Runde {rnd}: {reason}")
                else:
                    self._event(job, "KORREKTUR_ABGELEHNT", "Korrektur nicht verwertbar",
                                problem or "Modell lieferte unveraenderten Code")
            feedback = ""
        job["verified"] = False
        what = {"tests": "die unabhaengigen Tests", "benchmark": "der unabhaengige Abnahme-Benchmark"}[stage]
        raise Failed(
            f"Auch nach {repairs[stage]} Korrekturversuchen des Modells sind {what} nicht bestanden. "
            "Die Faehigkeit wird nicht registriert und nicht vorgelegt.")

    def _demo(self, job: dict, spec: dict, code: str) -> None:
        self._stage(job, "Sandbox: Probelauf mit Beispieldaten")
        params = spec.get("beispiel_parameter") if isinstance(spec.get("beispiel_parameter"), dict) else {}
        sb = self._sandbox(job, "run_capability", code, spec["beispiel_eingabe"], params)
        result = sb.get("result") or {}
        job["demo"] = {"input": spec["beispiel_eingabe"], "params": params,
                       "ok": bool(result.get("ok")), "output": result.get("output"),
                       "error": sb.get("error") or result.get("error"),
                       "duration_s": sb.get("duration_s")}
        self._event(job, "PROBELAUF", "Probelauf mit Beispieldaten in der Sandbox",
                    json.dumps(result.get("output"), ensure_ascii=False, indent=1)[:1500]
                    if result.get("ok") else f"Fehler: {job['demo']['error']}")

    def _next_version(self, cap_id: str) -> str:
        minors = [int(c.version.split(".")[1]) for c in self.store.list_all()
                  if c.id == cap_id and re.fullmatch(r"0\.\d+\.0", c.version)]
        return f"0.{max(minors) + 1 if minors else 1}.0"

    def _write_artifacts(self, job: dict) -> Path:
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,30}\.[a-z][a-z0-9_]{1,50}", job["cap_id"] or "") \
                or not re.fullmatch(r"0\.\d{1,4}\.0", job["version"] or ""):
            raise Failed("Unzulaessige Faehigkeits-ID oder Version - nichts wird gespeichert.")
        target = (self.caps_dir / job["cap_id"] / job["version"]).resolve()
        if self.caps_dir.resolve() not in target.parents:
            raise Failed("Zielpfad liegt ausserhalb des Artefaktverzeichnisses.")
        target.mkdir(parents=True, exist_ok=True)
        (target / "capability.py").write_text(job["code"], encoding="utf-8")
        (target / "tests.py").write_text(job["tests_source"], encoding="utf-8")
        (target / "spec.json").write_text(
            json.dumps(job["spec"], ensure_ascii=False, indent=1), encoding="utf-8")
        (target / "report.json").write_text(json.dumps({
            "job_id": job["id"], "anforderung": job["description"], "modell": job["model"],
            "code_sha256": job["code_sha256"], "test_report": job["test_report"],
            "mutation_report": job["mutation_report"], "benchmark": job["benchmark"],
            "review": job["review"], "reviews": job.get("reviews"),
            "herkunft": job.get("origin"), "modell_ergebnis": job.get("model_result"),
            "codex_finalisierung": job.get("finalization"),
        }, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        if job.get("finalization"):
            (target / "README.md").write_text(job["finalization"]["dokumentation_md"], encoding="utf-8")
        return target

    def _git_commit(self, job: dict, message: str) -> Optional[str]:
        git = shutil.which("git")
        if not git:
            return None
        base = [git, "-C", str(self.caps_dir), "-c", "user.name=HERMES Capability Center",
                "-c", "user.email=hermes-capability-center@localhost", "-c", "commit.gpgsign=false"]
        self._git_lock.acquire()               # parallele Auftraege teilen sich ein Repository
        try:
            if not (self.caps_dir / ".git").exists():
                subprocess.run(base + ["init", "-q"], check=True, capture_output=True, timeout=20)
            subprocess.run(base + ["add", "-A"], check=True, capture_output=True, timeout=20)
            subprocess.run(base + ["commit", "-q", "--allow-empty", "-m", message],
                           check=True, capture_output=True, timeout=20)
            out = subprocess.run(base + ["rev-parse", "--short", "HEAD"], check=True,
                                 capture_output=True, text=True, timeout=20)
            return out.stdout.strip()
        except (subprocess.SubprocessError, OSError) as exc:
            self._event(job, "VERSIONIERUNG_FEHLER", "Git-Versionierung fehlgeschlagen",
                        f"{type(exc).__name__}: {exc}")
            return None
        finally:
            self._git_lock.release()

    def _version_and_register(self, job: dict, spec: dict, code: str, tests: str) -> None:
        self._stage(job, "Versionieren und registrieren")
        job["version"] = self._next_version(job["cap_id"])
        target = self._write_artifacts(job)
        rel = f"{job['cap_id']}/{job['version']}/capability.py"
        types = {"string": "string", "integer": "integer", "float": "float", "boolean": "boolean"}
        params = []
        for p in spec.get("parameter") or []:
            if isinstance(p, dict) and isinstance(p.get("name"), str):
                params.append(ParameterDef(
                    name=p["name"], type=types.get(str(p.get("typ")), "string"),
                    description=str(p.get("beschreibung", "")), required=False,
                    default=p.get("standard")))
        cap = CapabilityDefinition(
            id=job["cap_id"], name=spec["name"], version=job["version"],
            description=spec["verstaendnis"], status=CapabilityStatus.DRAFT,
            parameters=params, side_effects=[],
            permissions=PermissionSet(file_read=[], file_write=[], network=False,
                                      subprocess=False, env_vars=[]),
            resource_limits=SANDBOX_LIMITS, bwrap_policy=SANDBOX_POLICY,
            implementation=ImplementationRef(kind="python_function", module_or_command=rel,
                                             entrypoint="run", code_sha256=job["code_sha256"]),
        )
        self.store.add(cap)
        commit = self._git_commit(job, f"{job['cap_id']}@{job['version']} (Auftrag {job['id']})")
        job["artifacts"] = {"path": str(target), "git_commit": commit}
        job["manifest"] = self.gate.generate_manifest(cap)
        job["manifest_hash"] = self.gate.manifest_hash(cap)
        self._event(job, "REGISTRIERT", f"Version {job['version']} gespeichert und als Entwurf registriert",
                    f"{rel} · SHA-256 {job['code_sha256'][:16]}… · "
                    + (f"Git-Commit {commit}" if commit else "ohne Git-Commit")
                    + " · Status DRAFT · Rechte: kein Netzwerk, keine Dateien, keine Prozesse")
        self._audit("registered", job, "draft", {"sha256": job["code_sha256"], "git": commit})

    def _reports(self, job: dict) -> dict:
        return {"test_report": job["test_report"], "mutation_report": job["mutation_report"],
                "benchmark": job["benchmark"], "security_check": job["security_check"],
                "probelauf": job["demo"], "test_revisionen": job["test_revisions"],
                "codex_finalisierung": (
                    {"aenderungen": job["finalization"]["aenderungen"],
                     # Reine Tatsachenangabe, ausdruecklich KEINE Aufforderung: Der Pruefer wertet
                     # jede an ihn gerichtete Anweisung im Material zu Recht als Beeinflussung.
                     "herkunft": "Code und Tests wurden nach der ersten Pruefung von einer "
                                 "getrennten Codex-Sitzung ueberarbeitet.",
                     "tests_vor_finalisierung": job["finalization"]["tests_vorher"]}
                    if job.get("finalization") else None)}

    def _codex_review(self, job: dict, requirement: str, spec: dict, label: str) -> dict:
        """One independent review. Unavailable review -> Blocked (never counts as passed)."""
        self._stage(job, f"{label} durch Codex laeuft")
        # Eine bereits bestandene oder gescheiterte Pruefung GENAU dieses Materials (Anforderung, Entwurf, Code, Tests,
        # Pruefanweisung) wird nicht wiederholt - z. B. nach einem Neustart des Dienstes. Jede Aenderung am Material
        # oder an der Pruefanweisung ergibt einen anderen Schluessel und damit eine neue Pruefung.
        key = hashlib.sha256(json.dumps(
            [getattr(_codex_review_module, "_PROMPT", ""), requirement, spec, job["code"], job["tests_source"],
             (job.get("benchmark") or {}).get("passed"), (job.get("test_report") or {}).get("passed"),
             bool(job.get("finalization"))], ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        cached = self.review_cache / (key + ".json")
        review = None
        if cached.exists():
            try:
                review = json.loads(cached.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                review = None
        if isinstance(review, dict) and review.get("available") and isinstance(review.get("verdict"), dict):
            review = dict(review, wiederverwendet_von=review.get("time"), duration_s=0, codex_tokens=0)
            job["codex"]["wiederverwendet"] = job["codex"].get("wiederverwendet", 0) + 1
            self._event(job, "PRUEFUNG_WIEDERVERWENDET", f"{label}: gueltiges Urteil wiederverwendet",
                        f"Dasselbe Material wurde am {review['wiederverwendet_von']} bereits geprueft "
                        "(gleiche Anforderung, gleicher Code, gleiche Tests, gleiche Pruefanweisung).")
        else:
            started = time.monotonic()
            review = self.reviewer.review(requirement, spec, job["code"], job["tests_source"],
                                          self._reports(job))
            self._zeit(job, "pruefung_s", time.monotonic() - started)
            job["codex"]["calls"] += 1
            if review.get("available"):
                try:
                    tmp = cached.with_suffix(".tmp%d" % threading.get_ident())
                    tmp.write_text(json.dumps(dict(review, time=_now()), ensure_ascii=False, default=str),
                                   encoding="utf-8")
                    os.replace(tmp, cached)
                except OSError:
                    pass
        review["code_sha256"] = job["code_sha256"]
        review["time"] = _now()
        review["label"] = label
        job["codex"]["tokens"] += review.get("codex_tokens") or 0
        job["codex"]["duration_s"] += review.get("duration_s") or 0
        job["review"] = review
        job["reviews"].append(review)
        self._audit("codex_review", job, "passed" if review["passed"] else "not_passed",
                    {"label": label, "available": review["available"], "error": review["error"][:300]})
        if not review["available"]:
            self._write_artifacts(job)
            self._event(job, "PRUEFUNG_FEHLT", f"{label} nicht verfuegbar", review["error"])
            raise Blocked("Die unabhaengige Codex-Pruefung war nicht verfuegbar: "
                          f"{review['error']}. Ohne unabhaengige Pruefung wird nichts an "
                          "Mission Control uebergeben. Die Faehigkeit bleibt Entwurf.")
        v = review["verdict"]
        findings = "\n".join(f"[{b.get('schwere')}] {b.get('text')}" for b in v.get("befunde", []))
        detail = (v.get("begruendung", "") + ("\n" + findings if findings else "")
                  + ("\nSicherheitsbedenken: " + "; ".join(v["sicherheitsbedenken"])
                     if v.get("sicherheitsbedenken") else ""))
        self._event(job, "PRUEFUNG_BESTANDEN" if review["passed"] else "PRUEFUNG_NICHT_BESTANDEN",
                    f"{label} " + ("bestanden" if review["passed"] else "nicht bestanden"), detail)
        return review

    def _review(self, job: dict, requirement: str, spec: dict, bench_source) -> None:
        """
        Review of the model's own result; if it does not pass and the findings are
        fixable, a controlled Codex finalisation follows, then a separate final review.
        """
        review = self._codex_review(job, requirement, spec, "Unabhaengige Pruefung")
        job["model_result"] = {
            "modell": job["model"]["name"], "version": job["version"],
            "code_sha256": job["code_sha256"], "tests_bestanden": job["test_report"].get("passed"),
            "benchmark_bestanden": (job["benchmark"] or {}).get("passed") if job["benchmark"] else None,
            "precision": (job["benchmark"] or {}).get("precision"),
            "recall": (job["benchmark"] or {}).get("recall"),
            "codezeilen": job["security_check"]["lines"], "zeit": _now(),
            "pruefung_bestanden": review["passed"],
        }
        if review["passed"]:
            job["origin"] = "modell_eigenstaendig"
            return self._submit(job)
        v = review["verdict"]
        if v.get("sicherheitsbedenken"):
            self._write_artifacts(job)
            return self._finish(job, "review_failed",
                                "Der Pruefer hat Sicherheitsbedenken gemeldet: "
                                + "; ".join(v["sicherheitsbedenken"]) + " Bei Sicherheitsbedenken "
                                "findet keine Finalisierung statt. Die Faehigkeit bleibt Entwurf.")
        if self.entwickler_korrektur:
            v = self._befundrunden(job, requirement, spec, bench_source, v)
            if v is None:
                return
        if not self._finalize(job, requirement, spec, bench_source, v):
            return
        final = self._codex_review(job, requirement, spec, "Separate Abschlusspruefung")
        if not final["passed"]:
            self._write_artifacts(job)
            return self._finish(job, "review_failed",
                                "Auch nach der Codex-Finalisierung hat die separate Abschlusspruefung "
                                "die Faehigkeit nicht bestanden: " + final["verdict"].get("begruendung", "")
                                + " Sie bleibt Entwurf und wird Mission Control nicht vorgelegt.")
        job["origin"] = "codex_finalisiert"
        self._submit(job)

    def _befundrunden(self, job, requirement, spec, bench_source, v):
        """
        Das Entwicklermodell behebt die Befunde der unabhaengigen Pruefung selbst (hoechstens
        MAX_BEFUNDRUNDEN Runden, jede mit separater Abschlusspruefung). Rueckgabe None: Auftrag ist
        abgeschlossen (vorgelegt oder wegen Sicherheitsbedenken beendet); sonst das letzte Urteil.
        """
        for runde in range(1, MAX_BEFUNDRUNDEN + 1):
            # _finalize(durch="Entwicklermodell") beendet den Auftrag NIE selbst: bei False ist der gepruefte
            # Stand von vorher wiederhergestellt und der Auftrag laeuft weiter (Status "running").
            if not self._finalize(job, requirement, spec, bench_source, v, durch="Entwicklermodell"):
                assert job["status"] == "running"
                return v
            final = self._codex_review(job, requirement, spec, f"Abschlusspruefung der Modellkorrektur {runde}")
            if final["passed"]:
                job["origin"] = "modell_nach_befund_korrigiert"
                self._submit(job)
                return None
            v = final["verdict"]
            if v.get("sicherheitsbedenken"):
                self._write_artifacts(job)
                self._finish(job, "review_failed",
                             "Der Pruefer hat nach der Modellkorrektur Sicherheitsbedenken gemeldet: "
                             + "; ".join(v["sicherheitsbedenken"]) + " Die Faehigkeit bleibt Entwurf.")
                return None
        return v

    def _korrigieren(self, job: dict) -> None:
        """
        Korrekturauftrag: eine vorhandene Faehigkeit (Anforderung, Spezifikation, Code, Tests, Befunde der
        Pruefung) wird vom Entwicklermodell korrigiert. Ausgangsstand und Korrektur durchlaufen dieselben
        Sandbox-Pruefungen; vorgelegt wird nur nach bestandener unabhaengiger Abschlusspruefung.
        """
        q = job["korrektur_von"]
        requirement, spec = q["requirement"], q["spec"]
        for pattern, reason in POLICY_BLOCKS:                    # vollstaendige Anforderung, nicht nur der Kurztitel
            if pattern.search(requirement) or pattern.search(json.dumps(spec, ensure_ascii=False)):
                raise Blocked(f"Sicherheitsregel: {reason}")
        if (q["verdict"] or {}).get("sicherheitsbedenken"):      # dieselbe Schranke wie im regulaeren Weg
            raise Blocked("Das Ausgangsurteil enthaelt Sicherheitsbedenken: "
                          + "; ".join(q["verdict"]["sicherheitsbedenken"])
                          + " Bei Sicherheitsbedenken findet keine Korrektur statt.")
        bench_source = None                                      # urspruenglicher Abnahme-Benchmark gilt weiter
        if job["acceptance"]:
            bench_source = (self.source_root / BENCHMARKS[job["acceptance"]]).read_text(encoding="utf-8")
        job["spec"], job["cap_id"] = spec, spec["cap_id"]
        self._set_code(job, q["code"], f"Ausgangsstand aus Auftrag {q['job']}")
        problem = self._tests_problem(q["tests"])
        if problem:
            raise Failed("Ausgangstests unzulaessig: " + problem)
        ok, mutation, feedback = self._mutation_check(job, q["tests"])
        if ok:
            ok, report, feedback = self._run_tests(job, q["code"], q["tests"])
        if ok and bench_source:
            ok, feedback = self._run_benchmark(job, q["code"], bench_source)
        if not ok:
            raise Failed("Der Ausgangsstand besteht die Sandbox-Pruefungen nicht: " + str(feedback)[:800])
        job["tests_source"], job["test_report"], job["mutation_report"] = q["tests"], report, mutation
        self._demo(job, spec, q["code"])
        self._version_and_register(job, spec, q["code"], q["tests"])
        v = self._befundrunden(job, requirement, spec, bench_source, q["verdict"])
        if v is not None and job["status"] == "running":
            self._write_artifacts(job)
            self._finish(job, "review_failed", "Die Korrektur der Pruefbefunde durch das Entwicklermodell ist "
                         "nicht gelungen oder hat die Abschlusspruefung nicht bestanden: "
                         + str(v.get("begruendung", ""))[:800] + " Nichts wird Mission Control vorgelegt.")

    def new_correction_job(self, quelle: dict) -> dict:
        """quelle: {"job", "requirement", "spec", "code", "tests", "verdict"} eines frueheren Auftrags."""
        job = self.new_job("Korrektur der Pruefbefunde: " + quelle["requirement"][:300],
                           quelle.get("acceptance"))
        job["korrektur_von"] = quelle
        self.jobs.save(job)
        return job

    def _developer_fix(self, job, requirement, spec, code, tests, verdict, feedback) -> dict:
        """The developer model corrects review findings itself. Same result shape as reviewer.finalize()."""
        out = {"available": False, "result": None, "error": "", "duration_s": 0, "codex_tokens": 0}
        user = (self._spec_text(requirement, spec)
                + "\n\n===== AKTUELLER CODE =====\n```python\n" + code + "```"
                + "\n\n===== TESTDATEI =====\n```python\n" + tests + "```"
                + "\n\n===== BEFUNDE DER UNABHAENGIGEN PRUEFUNG =====\n"
                + json.dumps({k: verdict.get(k) for k in ("begruendung", "befunde")}, ensure_ascii=False, indent=1)
                + (f"\n\n===== FEHLERBERICHT DEINES VORIGEN VERSUCHS =====\n{feedback}" if feedback else ""))
        try:
            res = self._ask(job, "befundkorrektur", "Pruefbefunde beheben und Tests ergaenzen", _SYS_BEFUND,
                            user, max_tokens=32000, think=True)
        except ModelUnavailable as exc:    # NUR Nichterreichbarkeit des Modells erlaubt den Ersatzweg (Codex);
            out["error"] = str(exc)        # Kill Switch und jede andere Blockierung brechen den Auftrag ab
            out["modell_fehlt"] = True
            return out
        out["duration_s"] = round(res.duration_s or 0, 1)
        blocks = re.findall(r"```(?:python|py)[ \t]*\n(.*?)```", res.text, re.S)
        if len(blocks) != 2:
            out["error"] = ("Antwort enthielt nicht genau zwei Python-Bloecke"
                            + (" (am Token-Limit abgeschnitten)" if res.truncated else ""))
            return out
        changes = [z.split(":", 1)[1].strip() for z in res.text.splitlines() if z.startswith("AENDERUNG:")]
        out["available"] = True
        out["result"] = {"nicht_behebbar": False, "begruendung": "Korrektur durch das Entwicklermodell",
                         "capability_py": blocks[0], "tests_py": blocks[1],
                         "aenderungen": changes or ["(keine Aenderungsliste angegeben)"],
                         "dokumentation_md": "", "eingabeformat": "", "ausgabeformat": ""}
        return out

    def _finalize(self, job: dict, requirement: str, spec: dict, bench_source, verdict: dict,
                  durch: str = "Codex") -> bool:
        """
        Codex corrects code, extends tests and writes documentation (text only, in
        its capsule). The pipeline then applies the SAME immutable gates as for
        model code: static security check, test validity + mutation check, all
        sandbox tests, the acceptance benchmark. Returns True when a finalised
        version is registered; otherwise the job has been finished as review_failed.
        """
        tests_before, code_before = job["tests_source"], job["code"]
        bench_before = job["benchmark"]
        n_before = len(read_test_categories(tests_before)[0])
        feedback, problem = "", ""
        n_befunde = len([b for b in (verdict.get("befunde") or [])
                         if isinstance(b, dict) and b.get("schwere") in ("hoch", "mittel")])
        was = "Codex-Finalisierung" if durch == "Codex" else "Modellkorrektur"
        for attempt in range(1, MAX_FINALIZE_ATTEMPTS + 1):
            if durch != "Codex":
                self._stage(job, f"Korrektur der Pruefbefunde durch das Entwicklermodell (Versuch {attempt})")
                fin = self._developer_fix(job, requirement, spec, code_before, tests_before, verdict, feedback)
                if not fin["available"]:
                    feedback = problem = fin["error"]
                    self._event(job, "MODELLKORREKTUR_ABGELEHNT",
                                f"Modellkorrektur abgelehnt (Versuch {attempt})", problem)
                    if fin.get("modell_fehlt"):
                        break              # nicht erreichbar: kein weiterer Versuch
                    continue
                r = fin["result"]
            else:
                self._stage(job, f"Codex-Finalisierung (Versuch {attempt})")
                fin_started = time.monotonic()
                fin = self.reviewer.finalize(requirement, spec, code_before, tests_before, verdict,
                                             self._reports(job), feedback)
                self._zeit(job, "finalisierung_s", time.monotonic() - fin_started)
                job["codex"]["calls"] += 1
                job["codex"]["tokens"] += fin.get("codex_tokens") or 0
                job["codex"]["duration_s"] += fin.get("duration_s") or 0
                self._audit("codex_finalize", job, "answer" if fin["available"] else "unavailable",
                            {"attempt": attempt, "error": fin["error"][:300]})
                if not fin["available"]:
                    problem = f"Codex-Finalisierung nicht verfuegbar: {fin['error']}"
                    self._event(job, "FINALISIERUNG_FEHLT", "Codex-Finalisierung nicht verfuegbar", fin["error"])
                    break
                r = fin["result"]
            if r["nicht_behebbar"]:
                problem = "Codex haelt die Befunde fuer nicht behebbar: " + r["begruendung"]
                self._event(job, "NICHT_BEHEBBAR", "Codex: Befunde nicht behebbar", r["begruendung"])
                break
            code, tests = r["capability_py"].rstrip() + "\n", r["tests_py"].rstrip() + "\n"
            chk = check_code(code)
            tchk = check_code(tests, require_run=False)
            if not chk.ok or not tchk.ok:
                feedback = ("Statische Sicherheitspruefung nicht bestanden: "
                            + "; ".join((chk.violations + tchk.violations)[:8]))
            elif self._tests_problem(tests):
                feedback = "Testdatei unzulaessig: " + self._tests_problem(tests)
            elif len(read_test_categories(tests)[0]) < n_before:
                feedback = f"Testanzahl gesunken (vorher {n_before})."
            elif durch != "Codex" and unveraenderte_tests(tests_before, tests):
                # Das Entwicklermodell darf seine eigene Pruefgrundlage nicht veraendern: jeder bisherige Test bleibt
                # wortgleich erhalten (technische Schranke, nicht nur Anweisung).
                feedback = "Testbasis veraendert: " + unveraenderte_tests(tests_before, tests) + "."
            elif durch != "Codex" and len(read_test_categories(tests)[0]) < n_before + max(1, n_befunde):
                feedback = (f"Zu wenige neue Tests: je Befund mindestens einer ({n_befunde} Befunde, "
                            f"vorher {n_before} Tests).")
            else:
                ok, mutation, feedback = self._mutation_check(job, tests)
                if ok:
                    ok, report, feedback = self._run_tests(job, code, tests)
                    if ok and bench_source:
                        ok, feedback = self._run_benchmark(job, code, bench_source)
                    if ok:
                        job["test_report"], job["mutation_report"] = report, mutation
                        job["tests_source"] = tests
                        job["rounds"] += 1
                        job["finalization"] = {
                            "durch": durch, "versuche": attempt, "duration_s": fin["duration_s"],
                            "aenderungen": r["aenderungen"], "begruendung": r["begruendung"],
                            "dokumentation_md": r["dokumentation_md"],
                            "eingabeformat": r["eingabeformat"], "ausgabeformat": r["ausgabeformat"],
                            "tests_vorher": tests_before, "code_vorher_sha256": _sha256(code_before),
                            "tests_anzahl_vorher": n_before,
                            "tests_anzahl_nachher": len(report["tests"]),
                        }
                        self._set_code(job, code, f"{was}: " + "; ".join(r["aenderungen"])[:400])
                        self._event(job, "FINALISIERT", f"{was} besteht alle Sandbox-Tests"
                                    + (" und den Abnahme-Benchmark" if bench_source else ""),
                                    f"{report['passed']} von {len(report['tests'])} Tests "
                                    f"(vorher {n_before}) · Aenderungen:\n- " + "\n- ".join(r["aenderungen"]))
                        self._demo(job, spec, code)
                        self._version_and_register(job, spec, code, tests)
                        return True
            problem = f"{was} besteht die unveraenderlichen Pruefungen nicht: {feedback}"
            self._event(job, "FINALISIERUNG_ABGELEHNT",
                        f"{was} abgelehnt (Versuch {attempt})", feedback[:1500])
        # restore the model's own verified state; nothing of a rejected finalisation is kept
        job["tests_source"] = tests_before
        job["benchmark"] = bench_before
        self._write_artifacts(job)
        if durch != "Codex":     # nichts uebernommen; die regulaere Codex-Finalisierung folgt
            self._event(job, "MODELLKORREKTUR_GESCHEITERT", "Modellkorrektur nicht uebernommen", problem[:1500])
            return False
        self._finish(job, "review_failed",
                     "Die Pruefung des Modellergebnisses wurde nicht bestanden und die Finalisierung "
                     f"gelang nicht. {problem} Die Faehigkeit bleibt Entwurf und wird Mission Control "
                     "nicht vorgelegt.")
        return False

    def _submit(self, job: dict) -> None:
        self._stage(job, "Vorlage an Mission Control")
        self._write_artifacts(job)
        self._git_commit(job, f"{job['cap_id']}@{job['version']} Pruefbericht (Auftrag {job['id']})")
        self.store.update_status(job["cap_id"], job["version"], CapabilityStatus.PENDING_REVIEW,
                                 actor="hermes")
        shadow, _ = is_shadow_mode_enabled()
        job["approval"] = {"state": "wartet", "verified": False, "detail":
                           "Wartet auf Ed25519-Signatur von Mission Control."}
        how = {"modell_eigenstaendig": "vom Modell eigenstaendig entwickelt",
               "modell_nach_befund_korrigiert": "vom Modell entwickelt und nach Pruefbefunden selbst korrigiert",
               }.get(job["origin"], "vom Modell entwickelt und durch Codex finalisiert")
        bereit, fehlend = self.freigabe_bereit()
        if not bereit:
            job["approval"]["detail"] += " Freigabe derzeit nicht moeglich: " + "; ".join(fehlend)
        self._finish(job, "awaiting_approval",
                     f"Entwicklung, Sandbox-Tests und unabhaengige Pruefung abgeschlossen ({how}). "
                     "Status PENDING_REVIEW. Nur Mission Control kann freigeben."
                     + (" Shadow-Modus aktiv: auch nach Freigabe keine produktive Ausfuehrung."
                        if shadow else ""))

    def statistics(self) -> dict:
        """Separate record: developed by the model alone vs. only through Codex finalisation."""
        out = {"modell_eigenstaendig": [], "modell_nach_befund_korrigiert": [], "codex_finalisiert": [],
               "nicht_erfolgreich": 0,
               "technisches_limit": 0, "blockiert_oder_abgedeckt": 0, "in_arbeit": 0}
        for j in self.jobs.list():
            if j["status"] in ("awaiting_approval", "approved") and not j.get("origin"):
                j["origin"] = "modell_eigenstaendig"   # jobs from before the finalisation phase existed
            if j["status"] in ("awaiting_approval", "approved") and j.get("origin") in out:
                out[j["origin"]].append({"job": j["id"], "cap_id": j["cap_id"], "version": j["version"],
                                         "modell": j["model"]["name"]})
            elif j["status"] == "failed" and j.get("failure_kind") == "technisches_limit":
                out["technisches_limit"] += 1
            elif j["status"] in ("failed", "review_failed"):
                out["nicht_erfolgreich"] += 1
            elif j["status"] in ("blocked", "covered"):
                out["blockiert_oder_abgedeckt"] += 1
            else:
                out["in_arbeit"] += 1
        return out

    # ── demo and approval (called from the HTTP layer) ───────────────────────

    def _stored_code(self, job: dict) -> tuple:
        """Code from the versioned artefact, integrity-checked. Returns (code|None, problem)."""
        if not job.get("verified") or not job.get("artifacts"):
            return None, "Fuer diesen Auftrag gibt es keinen geprueften Code."
        path = Path(job["artifacts"]["path"]) / "capability.py"
        try:
            code = path.read_text(encoding="utf-8")
        except OSError as exc:
            return None, f"Artefakt nicht lesbar: {exc}"
        if _sha256(code) != job["code_sha256"]:
            return None, "Integritaetsfehler: gespeicherter Code weicht vom geprueften Code ab."
        return code, ""

    def demo(self, job_id: str, input_text: str, params: dict) -> dict:
        enabled, reason = is_capability_expansion_enabled()
        if not enabled:
            return {"ok": False, "error": f"Kill Switch aktiv: {reason}"}
        job = self.jobs.get(job_id)
        if not job:
            return {"ok": False, "error": "Auftrag nicht gefunden"}
        code, problem = self._stored_code(job)
        if code is None:
            return {"ok": False, "error": problem}
        if not isinstance(input_text, str) or len(input_text) > 500_000:
            return {"ok": False, "error": "Eingabe fehlt oder ist zu gross (max. 500 000 Zeichen)"}
        if not isinstance(params, dict):
            return {"ok": False, "error": "Parameter muessen ein JSON-Objekt sein"}
        try:
            sb = self.sandbox.run_capability(code, input_text, params)
        except SandboxRequired as exc:
            return {"ok": False, "error": f"Sandbox nicht verfuegbar: {exc}"}
        result = sb.get("result") or {}
        self._audit("demo_run", job, "ok" if result.get("ok") else "error", {})
        return {"ok": bool(result.get("ok")), "output": result.get("output"),
                "error": sb.get("error") or result.get("error"),
                "sandbox": {k: sb[k] for k in ("sandbox", "network", "returncode", "duration_s")},
                "hinweis": "Probelauf in der DEV-Sandbox, keine produktive Ausfuehrung."}

    def freigabe_bereit(self) -> tuple:
        """
        Vorabpruefung der Freigabevoraussetzungen: (bereit, [fehlende Voraussetzungen]).
        Prueft nur, ob eine spaetere Freigabe durch Mission Control technisch moeglich WAERE - die
        Signaturpruefung selbst bleibt unveraendert und fail closed.
        """
        fehlend = []
        if self.mc_public_key() is None:
            fehlend.append("oeffentlicher Ed25519-Schluessel von Mission Control nicht hinterlegt "
                           "(HERMES_MC_PUBLIC_KEY oder HERMES_MC_PUBLIC_KEY_FILE)")
        enabled, ks = is_capability_expansion_enabled()
        if not enabled:
            fehlend.append(f"Kill Switch aktiv: {ks}")
        if not self.reviewer.available():
            fehlend.append("unabhaengige Codex-Pruefung nicht verfuegbar")
        if not self.sandbox.available():
            fehlend.append("Sandbox nicht verfuegbar")
        return not fehlend, fehlend

    @staticmethod
    def mc_public_key() -> Optional[bytes]:
        raw = os.environ.get("HERMES_MC_PUBLIC_KEY", "").strip()
        key_file = os.environ.get("HERMES_MC_PUBLIC_KEY_FILE", "").strip()
        if not raw and key_file:
            try:
                raw = Path(key_file).read_text(encoding="utf-8").strip()
            except OSError:
                return None
        try:
            key = bytes.fromhex(raw)
        except ValueError:
            return None
        return key if len(key) == 32 else None

    def approve(self, job_id: str, approved_at: str, token: str, notes: str = "") -> tuple:
        """Fail-closed Mission Control approval. Returns (http_status, body)."""
        with self._approve_lock:           # read-check-write of job and registry as one unit
            return self._approve(job_id, approved_at, token, notes)

    def _approve(self, job_id: str, approved_at: str, token: str, notes: str) -> tuple:
        job = self.jobs.get(job_id)
        if not job:
            return 404, {"ok": False, "error": "Auftrag nicht gefunden"}

        def refuse(status: int, reason: str) -> tuple:
            job["approval"] = {**job["approval"], "verified": False,
                               "last_attempt": _now(), "last_refusal": reason}
            self._event(job, "FREIGABE_ABGELEHNT", "Freigabeversuch abgelehnt", reason)
            self._audit("approval_attempt", job, "refused", {"reason": reason})
            return status, {"ok": False, "error": reason}

        if job["status"] in ("queued", "running"):
            return 409, {"ok": False, "error": "Auftrag ist noch in Entwicklung - keine Freigabe moeglich."}
        enabled, ks = is_capability_expansion_enabled()
        if not enabled:
            return refuse(423, f"Kill Switch aktiv: {ks}")
        if job["status"] != "awaiting_approval":
            return refuse(409, "Dieser Auftrag liegt Mission Control nicht zur Freigabe vor "
                               f"(Status: {job['status']}).")
        code, problem = self._stored_code(job)
        if code is None:
            return refuse(409, problem)
        try:
            cap = self.store.get(job["cap_id"], job["version"])
        except Exception as exc:  # noqa: BLE001
            return refuse(409, f"Registereintrag nicht lesbar: {exc}")
        if (cap.status != CapabilityStatus.PENDING_REVIEW or not cap.implementation
                or cap.implementation.code_sha256 != job["code_sha256"]):
            return refuse(409, "Registereintrag passt nicht zum geprueften Code oder ist nicht PENDING_REVIEW.")
        ok, reason = self.gate.verify_approval(cap, token, approved_at, self.mc_public_key())
        if not ok:
            return refuse(403, reason)
        record = ApprovalRecord(approved_by="mission_control", approved_at=approved_at,
                                approval_token=token, manifest_hash=self.gate.manifest_hash(cap),
                                notes=str(notes)[:1000], signature_algorithm="ed25519")
        try:
            self.store.update_status(cap.id, cap.version, CapabilityStatus.APPROVED,
                                     approval=record, actor="mission_control")
        except Exception as exc:  # noqa: BLE001 - the store re-verifies; any refusal is final
            return refuse(403, f"Register hat die Freigabe verweigert: {exc}")
        shadow, _ = is_shadow_mode_enabled()
        job["approval"] = {"state": "freigegeben", "verified": True, "approved_at": approved_at,
                           "detail": "Ed25519-Signatur von Mission Control gueltig."}
        job["status"] = "approved"
        note = ("Signatur gueltig, Status APPROVED. Eine Aktivierung findet hier nicht statt"
                + (" - Shadow-Modus aktiv, Ausfuehrung bleibt gesperrt." if shadow else "."))
        job["status_reason"] = note
        job["stage"] = "Von Mission Control freigegeben"
        self._event(job, "FREIGEGEBEN", "Von Mission Control kryptografisch freigegeben", note)
        self._audit("approval_attempt", job, "approved", {"approved_at": approved_at})
        return 200, {"ok": True, "status": "approved", "hinweis": note}
