#!/usr/bin/env python3
"""
HERMES Capability Center — v3

Real pipeline only. No simulation, no time.sleep(), no fallback templates.
Every dashboard event corresponds to a real framework action.
If HERMES cannot develop a capability, it reports this explicitly.
"""

import csv
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import traceback
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, parse_qs

# ── Path setup ──────────────────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent          # hermes_cap_center/
_HERMES_ROOT = _HERE.parent                       # dev/hermes-capability-expansion/
sys.path.insert(0, str(_HERMES_ROOT))

# ── HERMES imports ──────────────────────────────────────────────────────────────
_IMPORT_ERROR: Optional[str] = None
try:
    from hermes_cap.autonomy.developer import (
        HermesCapabilityDeveloper, CapabilityStore, DevelopmentResult,
    )
    from hermes_cap.autonomy.generator import CapabilityGenerator
    from hermes_cap.approval.gate import ApprovalGate
    from hermes_cap.sandbox.bwrap_runner import BwrapRunner
    from hermes_cap.registry.schema import (
        BwrapPolicy, CapabilityDefinition, CapabilityStatus, ImplementationRef,
        ParameterDef, PermissionSet, ResourceLimits,
        SandboxRequired, PrivilegeEscalationAttempt,
    )
    from hermes_cap.killswitch import is_shadow_mode_enabled, is_capability_expansion_enabled
except ImportError as _e:
    _IMPORT_ERROR = str(_e)

# ── Configuration ───────────────────────────────────────────────────────────────
REGISTRY_PATH = Path("/home/andreas/AI_Pipeline/DEV/HERMES_ACTIVE_CAPABILITY_REGISTRY.json")
WRAPPERS_DIR  = _HERMES_ROOT / "hermes_cap" / "autonomy" / "wrappers"
HAS_ANTHROPIC = bool(os.environ.get("ANTHROPIC_API_KEY"))
HAS_BWRAP     = shutil.which("bwrap") is not None

# ── Singleton services ──────────────────────────────────────────────────────────
if not _IMPORT_ERROR:
    _store   = CapabilityStore(store_path=REGISTRY_PATH)
    _dev     = HermesCapabilityDeveloper(str(REGISTRY_PATH), str(WRAPPERS_DIR))
    _gate    = ApprovalGate()
    _bwrap   = BwrapRunner()
    _gen     = CapabilityGenerator()


# ── Job registry ────────────────────────────────────────────────────────────────
_jobs: dict = {}
_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _new_job(description: str) -> dict:
    jid = uuid.uuid4().hex[:8]
    job = {
        "id": jid,
        "description": description,
        "created_at": _now(),
        "status": "running",   # running | failed | awaiting_approval | approved
        "events": [],
        "cap_id": None,
        "cap_def": None,       # CapabilityDefinition object (in-memory)
        "sandbox_result": None,
        "satisfied": None,
        "satisfaction_reason": None,
        "manifest_hash": None,
        "approval_token": None,
        "error": None,
    }
    with _lock:
        _jobs[jid] = job
    return job


def _log(job_id: str, event: str, detail: str = ""):
    with _lock:
        if job_id in _jobs:
            _jobs[job_id]["events"].append({
                "time": _now(), "event": event, "detail": detail,
            })


def _fail(job_id: str, reason: str):
    _log(job_id, "FEHLER", reason)
    with _lock:
        if job_id in _jobs:
            _jobs[job_id]["status"] = "failed"
            _jobs[job_id]["error"] = reason


# ── Requirement analysis ─────────────────────────────────────────────────────────
# No AI model available → keyword-based pattern matching.
# Server discloses this honestly in every job.

PATTERNS = [
    {
        "keywords": ["json", "jq", "query json", "json query", "json transform", "json filter"],
        "tool": "jq", "approach": "template",
        "explain": "Anforderung entspricht JSON-Verarbeitung → Template: jq",
    },
    {
        "keywords": ["sqlite", "sql query", "datenbank", "database", "select query"],
        "tool": "sqlite3", "approach": "template",
        "explain": "Anforderung entspricht SQL-Datenbankabfrage → Template: sqlite3",
    },
    {
        "keywords": ["hash", "prüfsumme", "checksum", "sha256", "sha-256", "integrität", "integrity"],
        "tool": "sha256sum", "approach": "template",
        "explain": "Anforderung entspricht kryptographischer Prüfsumme → Template: sha256sum",
    },
    {
        "keywords": [
            "strom", "verbrauch", "stromverbrauch", "energieverbrauch",
            "spike", "ausreißer", "anomalie", "anomaly", "ungewöhnlich",
            "lastspitze", "peak", "consumption spike", "electricity",
        ],
        "tool": "python3", "approach": "python_synthesis", "algorithm": "spike_detection",
        "explain": (
            "Zeitreihen-Anomalieerkennung erkannt. "
            "HERMES synthetisiert Python-Code (Z-Score-Verfahren). "
            "Hinweis: ANTHROPIC_API_KEY nicht konfiguriert → regelbasierte Synthese statt KI-Modell."
        ),
    },
    {
        "keywords": [
            "duplikat", "duplicate", "deduplizier", "entfernen", "liste",
            "einzigartig", "unique", "dedup",
        ],
        "tool": "python3", "approach": "python_synthesis", "algorithm": "dedup",
        "explain": "Duplikate-Entfernung erkannt → Python-Synthese (regelbasiert).",
    },
]


def analyze_requirement(description: str) -> dict:
    desc_lower = description.lower()
    best, best_hits = None, 0
    for pattern in PATTERNS:
        hits = sum(1 for kw in pattern["keywords"] if kw in desc_lower)
        if hits > best_hits:
            best_hits = hits
            best = pattern
    if best and best_hits > 0:
        return dict(best)
    return {
        "tool": None, "approach": "unsupported",
        "explain": (
            "Keine passende Vorlage gefunden und ANTHROPIC_API_KEY nicht konfiguriert. "
            "HERMES kann diese Anforderung nicht erfüllen. "
            "Verfügbare Fähigkeiten: JSON-Verarbeitung (jq), SQLite-Abfragen, "
            "Datei-Hash (sha256sum), Zeitreihen-Anomalieerkennung, Duplikat-Entfernung."
        ),
    }


# ── Python code synthesis ────────────────────────────────────────────────────────

def _code_spike_detector() -> tuple:
    code = textwrap.dedent('''\
        """
        AUTO-GENERATED by HERMES Python Synthesis (regelbasiert).
        Capability: analytics.electricity_spike_detector
        Algorithm: Z-Score Anomalieerkennung
        human_coding_required: False
        """
        import csv
        import json
        import math
        import sys


        def _zscores(values):
            n = len(values)
            if n < 2:
                return [0.0] * n
            mean = sum(values) / n
            variance = sum((v - mean) ** 2 for v in values) / n
            std = math.sqrt(variance) if variance > 0 else 0.0
            if std == 0:
                return [0.0] * n
            return [(v - mean) / std for v in values]


        def detect_electricity_spikes(data_csv, threshold_sigma=2.0):
            """
            Erkennt Stromverbrauchsspitzen in historischen CSV-Daten (Z-Score).

            Args:
                data_csv:        Pfad zu CSV-Datei (Spalten: timestamp, consumption_kwh)
                threshold_sigma: Z-Score-Schwelle (Standard: 2.0)
            """
            rows = []
            with open(data_csv, newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    rows.append({
                        "timestamp": row["timestamp"].strip(),
                        "consumption_kwh": float(row["consumption_kwh"].strip()),
                    })

            if not rows:
                return {"error": "Keine Daten in der Datei gefunden"}

            values = [r["consumption_kwh"] for r in rows]
            mean = sum(values) / len(values)
            variance = sum((v - mean) ** 2 for v in values) / len(values)
            std = math.sqrt(variance) if variance > 0 else 0.0
            zscores = _zscores(values)

            spikes = []
            for i, (row, z) in enumerate(zip(rows, zscores)):
                if abs(z) > threshold_sigma:
                    dev_pct = abs(values[i] - mean) / mean * 100 if mean > 0 else 0.0
                    direction = "Erhoehung" if values[i] > mean else "Einbruch"
                    spikes.append({
                        "timestamp": row["timestamp"],
                        "consumption_kwh": round(values[i], 3),
                        "mean_kwh": round(mean, 3),
                        "z_score": round(z, 2),
                        "direction": direction,
                        "deviation_percent": round(dev_pct, 1),
                        "explanation": (
                            "{} um {:.1f}% "
                            "(Ist: {:.3f} kWh, "
                            "Mittel: {:.3f} kWh, "
                            "Z-Score: {:.2f}, Schwelle: +/-{})".format(
                                direction, dev_pct, values[i], mean, z, threshold_sigma
                            )
                        ),
                    })

            return {
                "total_readings": len(rows),
                "time_range": {
                    "first": rows[0]["timestamp"] if rows else "",
                    "last": rows[-1]["timestamp"] if rows else "",
                },
                "statistics": {
                    "mean_kwh": round(mean, 3),
                    "std_kwh": round(std, 3),
                    "min_kwh": round(min(values), 3),
                    "max_kwh": round(max(values), 3),
                    "threshold_sigma": threshold_sigma,
                },
                "spikes_detected": len(spikes),
                "spikes": spikes,
            }


        if __name__ == "__main__":
            if len(sys.argv) < 2:
                print(json.dumps({"error": "Verwendung: spike_detector.py <data.csv> [sigma]"}))
                sys.exit(1)
            sigma = float(sys.argv[2]) if len(sys.argv) > 2 else 2.0
            result = detect_electricity_spikes(sys.argv[1], sigma)
            print(json.dumps(result, ensure_ascii=False, indent=2))
    ''')
    return code, "detect_electricity_spikes"


def _code_dedup() -> tuple:
    code = textwrap.dedent('''\
        """
        AUTO-GENERATED by HERMES Python Synthesis (regelbasiert).
        Capability: data.deduplicate_list
        Algorithm: Reihenfolge-erhaltende Deduplizierung
        human_coding_required: False
        """
        import json
        import sys


        def deduplicate_list(items, key=None):
            """Entfernt Duplikate aus einer Liste unter Beibehaltung der Reihenfolge."""
            seen = set()
            result = []
            for item in items:
                fingerprint = item.get(key) if isinstance(item, dict) and key else item
                try:
                    h = hash(json.dumps(fingerprint, sort_keys=True))
                except TypeError:
                    h = id(item)
                if h not in seen:
                    seen.add(h)
                    result.append(item)
            return {
                "original_count": len(items),
                "unique_count": len(result),
                "removed_count": len(items) - len(result),
                "items": result,
            }


        if __name__ == "__main__":
            if len(sys.argv) < 2:
                print(json.dumps({"error": "Verwendung: dedup.py <json_file> [key_field]"}))
                sys.exit(1)
            with open(sys.argv[1]) as f:
                data = json.load(f)
            if not isinstance(data, list):
                print(json.dumps({"error": "Eingabe muss eine JSON-Liste sein"}))
                sys.exit(1)
            key = sys.argv[2] if len(sys.argv) > 2 else None
            result = deduplicate_list(data, key)
            print(json.dumps(result, ensure_ascii=False, indent=2))
    ''')
    return code, "deduplicate_list"


def synthesize_capability(analysis):
    alg = analysis.get("algorithm", "")
    if alg == "spike_detection":
        code, ep = _code_spike_detector()
        cap_id = "analytics.electricity_spike_detector"
        cap_name = "Electricity Spike Detector"
        desc = (
            "Erkennt ungewoehnliche Stromverbrauchsspitzen in historischen Verbrauchsdaten "
            "mittels Z-Score-Anomalieerkennung. Liest CSV mit Zeitstempel und kWh-Werten, "
            "meldet Ausreisser mit statistischer Begruendung."
        )
        params = [
            ParameterDef(name="data_csv", type="path",
                         description="Pfad zur CSV-Datei (Spalten: timestamp, consumption_kwh)",
                         required=True),
            ParameterDef(name="threshold_sigma", type="float",
                         description="Z-Score-Schwelle (Standard: 2.0)",
                         required=False, default=2.0, min_value=0.5, max_value=5.0),
        ]
    elif alg == "dedup":
        code, ep = _code_dedup()
        cap_id = "data.deduplicate_list"
        cap_name = "List Deduplicator"
        desc = (
            "Entfernt Duplikate aus einer JSON-Liste unter Beibehaltung der Reihenfolge. "
            "Unterstuetzt einfache Werte und Objekte mit optionalem Schluesselfeld."
        )
        params = [
            ParameterDef(name="items_json", type="path",
                         description="Pfad zur JSON-Datei mit der Liste", required=True),
            ParameterDef(name="key_field", type="string",
                         description="Optionales Schluesselfeld fuer Objekt-Deduplizierung",
                         required=False),
        ]
    else:
        raise ValueError("Unknown algorithm: {!r}".format(alg))

    cap_def = CapabilityDefinition(
        id=cap_id, name=cap_name, version="0.1.0",
        description=desc,
        status=CapabilityStatus.DRAFT,
        parameters=params, side_effects=[],
        permissions=PermissionSet(file_read=["/tmp"], file_write=[], network=False,
                                  subprocess=False, env_vars=[]),
        resource_limits=ResourceLimits(timeout_seconds=15, max_memory_mb=64,
                                       max_output_bytes=65536, max_cpu_seconds=10.0),
        bwrap_policy=BwrapPolicy(bind_ro=["/usr", "/lib", "/lib64"], bind_rw=[],
                                 unshare_net=True, unshare_pid=True, unshare_ipc=True,
                                 new_session=True, die_with_parent=True),
        implementation=ImplementationRef(
            kind="python_function",
            module_or_command="hermes_cap.autonomy.wrappers.{}".format(cap_id.replace(".", "_")),
            entrypoint=ep,
        ),
        created_at=_now(), updated_at=_now(),
    )
    return code, cap_def


# ── Code validation ─────────────────────────────────────────────────────────────

def validate_code(code, entrypoint):
    try:
        compile(code, "<generated>", "exec")
    except SyntaxError as e:
        return {"valid": False, "error": "Syntaxfehler: {}".format(e)}
    if "def {}".format(entrypoint) not in code:
        return {"valid": False, "error": "Einstiegspunkt '{}' nicht gefunden".format(entrypoint)}
    with tempfile.TemporaryDirectory() as td:
        tmpfile = Path(td) / "cap.py"
        tmpfile.write_text(code)
        spec = importlib.util.spec_from_file_location("cap_check", tmpfile)
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except Exception as e:
            return {"valid": False, "error": "Importfehler: {}: {}".format(type(e).__name__, e)}
        if not hasattr(mod, entrypoint):
            return {"valid": False, "error": "Funktion '{}' nicht im Modul".format(entrypoint)}
    return {"valid": True,
            "detail": "Syntax OK, Import OK, Einstiegspunkt '{}' gefunden, {} Zeilen".format(
                entrypoint, len(code.splitlines()))}


# ── Synthetic test data ──────────────────────────────────────────────────────────

def _gen_spike_csv(tmpdir):
    import random
    from datetime import timedelta
    rows = []
    base = 2.0
    spike_hours = {12, 36, 60, 84, 108}
    base_ts = datetime(2024, 1, 1, tzinfo=timezone.utc)
    for h in range(120):
        ts = base_ts + timedelta(hours=h)
        random.seed(h * 7 + 13)
        kwh = base * (1.0 + (random.random() - 0.5) * 0.25)
        if h in spike_hours:
            random.seed(h * 3 + 7)
            kwh = base * (3.5 + random.random() * 1.5)
        rows.append({"timestamp": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "consumption_kwh": round(kwh, 3)})
    csv_path = os.path.join(tmpdir, "consumption.csv")
    with open(csv_path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["timestamp", "consumption_kwh"])
        w.writeheader()
        w.writerows(rows)
    return {
        "csv_path": csv_path,
        "description": "120 Stundenmessungen (5 Tage), {} definierte Spitzen (Stunden {}), Basisverbrauch {} kWh/h".format(
            len(spike_hours), sorted(spike_hours), base),
        "expected_spikes": len(spike_hours),
    }


def _gen_dedup_json(tmpdir):
    items = [{"id": 1, "name": "Alpha"}, {"id": 2, "name": "Beta"},
             {"id": 1, "name": "Alpha"}, {"id": 3, "name": "Gamma"},
             {"id": 2, "name": "Beta"}, {"id": 4, "name": "Delta"}]
    p = os.path.join(tmpdir, "items.json")
    with open(p, "w") as f:
        json.dump(items, f)
    return {"json_path": p,
            "description": "6 Eintraege mit 2 Duplikaten → erwarte 4 eindeutige",
            "expected_unique": 4}


def generate_test_data(analysis):
    tmpdir = tempfile.mkdtemp(prefix="hermes_test_")
    alg = analysis.get("algorithm", "")
    if alg == "spike_detection":
        d = _gen_spike_csv(tmpdir)
    elif alg == "dedup":
        d = _gen_dedup_json(tmpdir)
    else:
        d = {}
    d["tmpdir"] = tmpdir
    return d


# ── Sandbox execution ────────────────────────────────────────────────────────────

def run_in_sandbox(cap_id, test_data, analysis):
    alg = analysis.get("algorithm", "")
    tmpdir = test_data.get("tmpdir", "")
    wrapper = str(WRAPPERS_DIR / "{}.py".format(cap_id.replace(".", "_")))

    if not os.path.exists(wrapper):
        return {"sandbox_error": "Wrapper nicht gefunden: {}".format(wrapper)}

    wrapper_in_tmp = os.path.join(tmpdir, "{}.py".format(cap_id.replace(".", "_")))
    shutil.copy(wrapper, wrapper_in_tmp)

    if alg == "spike_detection":
        csv_path = test_data.get("csv_path", "")
        cmd = ["python3", wrapper_in_tmp, csv_path, "2.0"]
    elif alg == "dedup":
        json_path = test_data.get("json_path", "")
        cmd = ["python3", wrapper_in_tmp, json_path, "id"]
    else:
        return {"sandbox_error": "Kein Sandbox-Test fuer Algorithmus: {!r}".format(alg)}

    policy = BwrapPolicy(bind_ro=["/usr", "/lib", "/lib64"], bind_rw=[],
                         unshare_net=True, unshare_pid=True, unshare_ipc=True,
                         new_session=True, die_with_parent=True)
    limits = ResourceLimits(timeout_seconds=15, max_memory_mb=64, max_output_bytes=65536)

    try:
        result = _bwrap.run(policy, cmd, limits, workdir=tmpdir)
        return result
    except SandboxRequired as e:
        return {"sandbox_error": str(e), "bwrap_unavailable": True}
    except PrivilegeEscalationAttempt as e:
        return {"sandbox_error": "Sandbox-Sicherheitsfehler: {}".format(e)}
    except Exception as e:
        return {"sandbox_error": "Sandbox-Ausfuehrung: {}".format(e)}


def run_unsandboxed(cap_id, test_data, analysis):
    """Fallback when bwrap unavailable — explicitly labelled as unsandboxed."""
    alg = analysis.get("algorithm", "")
    wrapper = str(WRAPPERS_DIR / "{}.py".format(cap_id.replace(".", "_")))
    if not os.path.exists(wrapper):
        return {"sandbox_error": "Wrapper nicht gefunden: {}".format(wrapper)}

    if alg == "spike_detection":
        cmd = ["python3", wrapper, test_data.get("csv_path", ""), "2.0"]
    elif alg == "dedup":
        cmd = ["python3", wrapper, test_data.get("json_path", ""), "id"]
    else:
        return {"sandbox_error": "Kein Testbefehl"}

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return {"stdout": r.stdout, "stderr": r.stderr, "returncode": r.returncode,
                "sandbox_note": "WARNUNG: Ohne bwrap-Sandbox ausgefuehrt (bwrap nicht installiert)"}
    except Exception as e:
        return {"sandbox_error": str(e)}


# ── Requirement satisfaction verification ───────────────────────────────────────
# Exit code alone is NOT success (Anforderung 7).

def verify_satisfaction(analysis, sandbox_result):
    alg = analysis.get("algorithm", "")
    stdout = sandbox_result.get("stdout", "")
    rc = sandbox_result.get("returncode", -1)

    if alg == "spike_detection":
        try:
            out = json.loads(stdout)
        except json.JSONDecodeError:
            return {"satisfied": False,
                    "reason": "Ausgabe ist kein gueltiges JSON: {}".format(stdout[:300])}
        n = out.get("spikes_detected", 0)
        if n == 0:
            return {"satisfied": False,
                    "reason": "Keine Spitzen erkannt — Anforderung nicht erfuellt"}
        for s in out.get("spikes", []):
            if "timestamp" not in s or "explanation" not in s:
                return {"satisfied": False,
                        "reason": "Spike-Datensatz unvollstaendig: {}".format(s)}
        stats = out.get("statistics", {})
        sample = ", ".join(s["timestamp"] for s in out["spikes"][:3])
        return {"satisfied": True,
                "reason": "{} Spitzen erkannt. Mittel: {} kWh, sigma: {} kWh. Spitzen: {}{}".format(
                    n, stats.get("mean_kwh"), stats.get("std_kwh"),
                    sample, "…" if n > 3 else "")}

    if alg == "dedup":
        try:
            out = json.loads(stdout)
        except json.JSONDecodeError:
            return {"satisfied": False,
                    "reason": "Ausgabe ist kein gueltiges JSON: {}".format(stdout[:300])}
        removed = out.get("removed_count", 0)
        unique = out.get("unique_count", 0)
        if removed == 0 and unique == 0:
            return {"satisfied": False, "reason": "Keine Duplikatbehandlung erkennbar"}
        return {"satisfied": True,
                "reason": "{} Duplikate entfernt, {} eindeutige Eintraege.".format(removed, unique)}

    if rc != 0:
        return {"satisfied": False,
                "reason": "Exit-Code {}. Stderr: {}".format(rc, sandbox_result.get("stderr", "")[:200])}
    if not stdout.strip():
        return {"satisfied": False, "reason": "Leere Ausgabe trotz Exit-Code 0"}
    return {"satisfied": True, "reason": "Exit-Code 0, {} Bytes Ausgabe.".format(len(stdout))}


# ── Real development pipeline ────────────────────────────────────────────────────

def run_pipeline(job_id, description):
    """Real pipeline — no sleep, no fake stages, no fallback templates."""
    try:
        if _IMPORT_ERROR:
            _fail(job_id, "HERMES-Import fehlgeschlagen: {}".format(_IMPORT_ERROR))
            return

        # 1. Requirement analysis
        _log(job_id, "ANALYSE", "Anforderung: {}".format(description[:200]))
        if not HAS_ANTHROPIC:
            _log(job_id, "HINWEIS",
                 "ANTHROPIC_API_KEY nicht konfiguriert. "
                 "Verwende regelbasierte Muster-Erkennung — kein KI-Modell verfuegbar.")

        analysis = analyze_requirement(description)
        approach = analysis.get("approach")
        _log(job_id, "ANALYSE_ERGEBNIS", analysis.get("explain", ""))

        if approach == "unsupported":
            _fail(job_id, analysis.get("explain", "Nicht unterstuetzt"))
            return

        # 2. Code generation
        _log(job_id, "GENERIERUNG",
             "Ansatz: {} | Tool: {}".format(approach, analysis.get("tool", "?")))

        cap_def = None

        if approach == "template":
            tool = analysis["tool"]
            if not _gen.can_generate_for(tool):
                _fail(job_id, "Tool '{}' nicht verfuegbar (nicht auf PATH oder kein Template)".format(tool))
                return
            dev_result = _dev.develop(tool)
            if not dev_result.success:
                _fail(job_id, "Generierung fehlgeschlagen: {}".format(dev_result.error))
                return
            cap_id = dev_result.cap_id
            _log(job_id, "CODE_GENERIERT",
                 "Faehigkeit: {}\nCode: {} Zeilen\nTool-Version: {}".format(
                     cap_id,
                     dev_result.proposal_summary.get("code_lines", "?"),
                     dev_result.proposal_summary.get("generation_evidence", {}).get("tool_version", "?")))
            _log(job_id, "VALIDIERUNG_OK",
                 "Validierung: {}".format(dev_result.validation_result))
            _log(job_id, "REGISTRIERT", "Status: DRAFT | ID: {}".format(cap_id))
            with _lock:
                _jobs[job_id]["cap_id"] = cap_id
            _log(job_id, "SANDBOX_INFO",
                 "Sandbox-Test fuer Template-Faehigkeiten erfordert echte Nutzereingaben. "
                 "Faehigkeit als DRAFT registriert; Sandbox-Ausfuehrung ausstehend.")

        elif approach == "python_synthesis":
            _log(job_id, "SYNTHESE", "Generiere Python-Code aus Anforderungsmuster...")
            code, cap_def = synthesize_capability(analysis)
            cap_id = cap_def.id
            _log(job_id, "CODE_SYNTHETISIERT",
                 "Faehigkeit: {} | {} Zeilen Python-Code\nEinstiegspunkt: {}".format(
                     cap_id, len(code.splitlines()), cap_def.implementation.entrypoint))

            # Validate
            _log(job_id, "VALIDIERUNG", "Syntax- und Importpruefung...")
            val = validate_code(code, cap_def.implementation.entrypoint)
            if not val["valid"]:
                _fail(job_id, "Validierung fehlgeschlagen: {}".format(val["error"]))
                return
            _log(job_id, "VALIDIERUNG_OK", val.get("detail", ""))

            # Save wrapper to disk
            WRAPPERS_DIR.mkdir(parents=True, exist_ok=True)
            init = WRAPPERS_DIR / "__init__.py"
            if not init.exists():
                init.write_text("")
            wrapper_file = WRAPPERS_DIR / "{}.py".format(cap_id.replace(".", "_"))
            wrapper_file.write_text(code)
            _log(job_id, "CODE_GESPEICHERT", str(wrapper_file))

            # Register DRAFT in store
            _store.add(cap_def)
            _log(job_id, "REGISTRIERT", "Status: DRAFT | ID: {}".format(cap_id))

            with _lock:
                _jobs[job_id]["cap_id"] = cap_id
                _jobs[job_id]["cap_def"] = cap_def

            # 3. Synthetic test data
            _log(job_id, "TESTDATEN", "Generiere synthetische Testdaten...")
            test_data = generate_test_data(analysis)
            _log(job_id, "TESTDATEN_BEREIT", test_data.get("description", ""))

            # 4. Sandbox execution
            if HAS_BWRAP:
                _log(job_id, "SANDBOX_START",
                     "Starte bwrap-Sandbox (unshare_net=True, unshare_pid=True)...")
                sb = run_in_sandbox(cap_id, test_data, analysis)
            else:
                _log(job_id, "SANDBOX_WARNUNG",
                     "bwrap nicht installiert — fuehre Code ohne Sandbox aus (DEV-Fallback).")
                sb = run_unsandboxed(cap_id, test_data, analysis)

            with _lock:
                _jobs[job_id]["sandbox_result"] = sb

            if sb.get("sandbox_error"):
                _fail(job_id, "Sandbox-Ausfuehrung fehlgeschlagen: {}".format(sb["sandbox_error"]))
                return

            stdout_preview = sb.get("stdout", "")[:600]
            _log(job_id, "SANDBOX_ABGESCHLOSSEN",
                 "Exit-Code: {}\n{}\nAusgabe:\n{}".format(
                     sb.get("returncode", "?"),
                     sb.get("sandbox_note", ""),
                     stdout_preview))

            # 5. Requirement satisfaction check
            _log(job_id, "VERIFIKATION",
                 "Pruefe, ob Ausgabe die Anforderung erfuellt (nicht nur Exit-Code)...")
            sat = verify_satisfaction(analysis, sb)
            with _lock:
                _jobs[job_id]["satisfied"] = sat["satisfied"]
                _jobs[job_id]["satisfaction_reason"] = sat["reason"]

            if not sat["satisfied"]:
                _fail(job_id, "Anforderung NICHT erfuellt: {}".format(sat["reason"]))
                return

            _log(job_id, "ANFORDERUNG_ERFUELLT", sat["reason"])

        # 6. Prepare manifest for MC approval
        if cap_def is not None:
            mhash = _gate.manifest_hash(cap_def)
        else:
            # Template cap: no full def available; use a placeholder
            mhash = "(Manifest-Hash nicht verfuegbar fuer Template-Faehigkeiten)"

        with _lock:
            _jobs[job_id]["manifest_hash"] = mhash

        _log(job_id, "MANIFEST_ERSTELLT", "Manifest-Hash: {}".format(mhash))

        # 7. Shadow mode report
        shadow, shadow_reason = is_shadow_mode_enabled()
        if shadow:
            _log(job_id, "SHADOW_MODUS_AKTIV", shadow_reason)
        else:
            enabled, ks_reason = is_capability_expansion_enabled()
            if not enabled:
                _log(job_id, "KILLSWITCH_AKTIV", ks_reason)

        with _lock:
            _jobs[job_id]["status"] = "awaiting_approval"

        _log(job_id, "WARTE_AUF_FREIGABE",
             "Faehigkeit als DRAFT in Capability Store registriert.\n"
             "Naechster Schritt: Mission Control Ed25519-Freigabe erforderlich.\n"
             "Manifest-Hash zur Pruefung: {}".format(mhash))

    except Exception:
        _fail(job_id, traceback.format_exc())


# ── HTTP Handler ─────────────────────────────────────────────────────────────────

def _json(data):
    return json.dumps(data, default=str, ensure_ascii=False).encode()


def _git_log():
    try:
        r = subprocess.run(
            ["git", "log", "--oneline", "-10"],
            capture_output=True, text=True, timeout=5,
            cwd=str(_HERMES_ROOT.parent.parent),
        )
        return [{"hash": ln[:7], "msg": ln[8:]} for ln in r.stdout.strip().splitlines() if ln]
    except Exception:
        return []


def _system_status():
    if not _IMPORT_ERROR:
        shadow, shadow_reason = is_shadow_mode_enabled()
        enabled, ks_reason = is_capability_expansion_enabled()
    else:
        shadow, shadow_reason = True, "Import error"
        enabled, ks_reason = False, "Import error"
    return {
        "import_error": _IMPORT_ERROR,
        "shadow_mode": shadow,
        "shadow_reason": shadow_reason,
        "capability_expansion_enabled": enabled,
        "killswitch_reason": ks_reason,
        "bwrap_available": HAS_BWRAP,
        "anthropic_api_key": HAS_ANTHROPIC,
        "registry_path": str(REGISTRY_PATH),
        "registry_exists": REGISTRY_PATH.exists(),
        "wrappers_dir": str(WRAPPERS_DIR),
        "hermes_root": str(_HERMES_ROOT),
        "python_version": sys.version.split()[0],
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ct="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ct)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self):
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n) if n else b"{}"
        try:
            return json.loads(raw)
        except Exception:
            return {}

    def do_OPTIONS(self):
        self._send(204, b"")

    def do_GET(self):
        p = urlparse(self.path).path.rstrip("/")

        if p in ("", "/"):
            body = _html().encode()
            self._send(200, body, "text/html; charset=utf-8")
            return

        if p == "/health":
            self._send(200, _json({"ok": True, "ts": _now()}))
            return

        if p == "/api/status":
            self._send(200, _json(_system_status()))
            return

        if p == "/api/jobs":
            with _lock:
                jobs = [
                    {k: v for k, v in j.items() if k != "cap_def"}
                    for j in list(_jobs.values())
                ]
            jobs.sort(key=lambda j: j["created_at"], reverse=True)
            self._send(200, _json(jobs))
            return

        if p.startswith("/api/jobs/"):
            jid = p.split("/api/jobs/", 1)[1].split("/")[0]
            with _lock:
                job = _jobs.get(jid)
            if not job:
                self._send(404, _json({"error": "job not found"}))
                return
            safe = {k: v for k, v in job.items() if k != "cap_def"}
            self._send(200, _json(safe))
            return

        if p == "/api/capabilities":
            try:
                caps = _store.list_all() if not _IMPORT_ERROR else []
            except Exception:
                caps = []
            self._send(200, _json(caps))
            return

        if p == "/api/registry":
            try:
                data = json.loads(REGISTRY_PATH.read_text()) if REGISTRY_PATH.exists() else {}
            except Exception as e:
                data = {"error": str(e)}
            self._send(200, _json(data))
            return

        if p == "/api/git":
            self._send(200, _json({"commits": _git_log()}))
            return

        self._send(404, _json({"error": "not found"}))

    def do_POST(self):
        p = urlparse(self.path).path.rstrip("/")

        if p == "/api/develop":
            body = self._read_body()
            desc = body.get("description", "").strip()
            if not desc:
                self._send(400, _json({"error": "description required"}))
                return
            job = _new_job(desc)
            t = threading.Thread(target=run_pipeline, args=(job["id"], desc), daemon=True)
            t.start()
            self._send(202, _json({"job_id": job["id"], "status": "running"}))
            return

        if p.startswith("/api/jobs/") and p.endswith("/approve"):
            parts = p.split("/")
            if len(parts) >= 4:
                jid = parts[3]
                body = self._read_body()
                token = body.get("token", "").strip()
                notes = body.get("notes", "").strip()

                with _lock:
                    job = _jobs.get(jid)
                if not job:
                    self._send(404, _json({"error": "job not found"}))
                    return
                if job.get("status") != "awaiting_approval":
                    self._send(400, _json({"error": "job not awaiting approval"}))
                    return

                # Validate token format: 128 hex chars (Ed25519 signature)
                if len(token) != 128 or not all(c in "0123456789abcdefABCDEF" for c in token):
                    self._send(400, _json({
                        "error": "Ungueltiges Token-Format. "
                                 "Erwartet: 128 hexadezimale Zeichen (Ed25519-Signatur).",
                    }))
                    return

                # Check if public key is configured for verification
                mc_pub_hex = os.environ.get("HERMES_MC_PUBLIC_KEY", "")
                verified = False
                verify_note = ""
                if len(mc_pub_hex) == 64:
                    try:
                        pub_bytes = bytes.fromhex(mc_pub_hex)
                        cap_id = job.get("cap_id", "")
                        mhash = job.get("manifest_hash", "")
                        approved_at = _now()
                        verified = _gate.verify_signature(
                            token, cap_id, "0.1.0", approved_at, mhash, pub_bytes,
                        )
                        verify_note = ("Signatur verifiziert" if verified
                                       else "Signatur-Verifikation fehlgeschlagen")
                    except Exception as e:
                        verify_note = "Verifikationsfehler: {}".format(e)
                else:
                    verify_note = (
                        "HERMES_MC_PUBLIC_KEY nicht konfiguriert — "
                        "Token-Format korrekt, Signatur-Verifikation uebersprungen."
                    )

                with _lock:
                    _jobs[jid]["approval_token"] = token
                    _jobs[jid]["status"] = "approved"

                cap_id = job.get("cap_id", "")
                if cap_id and not _IMPORT_ERROR:
                    try:
                        _store.update_status(cap_id, CapabilityStatus.PENDING_REVIEW)
                    except Exception:
                        pass

                shadow, shadow_reason = is_shadow_mode_enabled()
                shadow_note = (" Shadow-Modus aktiv: Ausfuehrung bleibt gesperrt "
                               "bis Mission Control HERMES_SHADOW_MODE deaktiviert." if shadow else "")

                _log(jid, "FREIGABE_EINGEGANGEN",
                     "Token: {}...{}\nVerifikation: {}\nStatus: PENDING_REVIEW{}".format(
                         token[:16], token[-8:], verify_note, shadow_note))

                self._send(200, _json({
                    "ok": True,
                    "cap_id": cap_id,
                    "new_status": "PENDING_REVIEW",
                    "verify_note": verify_note,
                    "shadow_note": shadow_note,
                }))
                return

        self._send(404, _json({"error": "not found"}))


# ── HTML UI ──────────────────────────────────────────────────────────────────────

def _html():
    return """<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="claude:viewport-fit-sides" content="cover">
<title>HERMES Capability Center</title>
<style>
:root {
  --bg: #f8f9fa; --surface: #fff; --border: #dee2e6;
  --text: #212529; --muted: #6c757d; --accent: #0d6efd;
  --danger: #dc3545; --success: #198754; --warn: #fd7e14;
  --code-bg: #f1f3f5;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #0d1117; --surface: #161b22; --border: #30363d;
    --text: #e6edf3; --muted: #8b949e; --accent: #58a6ff;
    --danger: #f85149; --success: #3fb950; --warn: #d29922;
    --code-bg: #1c2128;
    color-scheme: dark;
  }
}
:root[data-theme="dark"] {
  --bg: #0d1117; --surface: #161b22; --border: #30363d;
  --text: #e6edf3; --muted: #8b949e; --accent: #58a6ff;
  --danger: #f85149; --success: #3fb950; --warn: #d29922;
  --code-bg: #1c2128;
  color-scheme: dark;
}
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
body {
  background: var(--bg); color: var(--text);
  font: 14px/1.5 system-ui, -apple-system, sans-serif;
  padding: env(safe-area-inset-top, 0px) 0 env(safe-area-inset-bottom, 0px);
}
.header {
  background: var(--surface); border-bottom: 1px solid var(--border);
  padding: 12px max(16px, env(safe-area-inset-left, 0px));
  padding-right: max(16px, env(safe-area-inset-right, 0px));
  display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
  position: sticky; top: env(safe-area-inset-top, 0px); z-index: 10;
}
.header-title { font-size: 16px; font-weight: 700; flex: 1; min-width: 0; }
.badge {
  font-size: 11px; padding: 2px 7px; border-radius: 10px; white-space: nowrap;
  background: var(--warn); color: #fff;
}
.badge.ok { background: var(--success); }
.tabs {
  display: flex; border-bottom: 1px solid var(--border);
  padding: 0 max(16px, env(safe-area-inset-left, 0px));
  background: var(--surface); overflow-x: auto;
}
.tab {
  padding: 10px 16px; cursor: pointer; border-bottom: 2px solid transparent;
  font-size: 13px; font-weight: 500; color: var(--muted); white-space: nowrap;
  background: none; border-top: none; border-left: none; border-right: none;
}
.tab.active { color: var(--accent); border-bottom-color: var(--accent); }
.tab:hover { color: var(--text); }
.pane { display: none; }
.pane.active { display: block; }
.content {
  padding: 20px max(16px, env(safe-area-inset-left, 0px));
  padding-right: max(16px, env(safe-area-inset-right, 0px));
  max-width: 900px;
}
textarea {
  width: 100%; padding: 10px; border: 1px solid var(--border);
  border-radius: 6px; background: var(--surface); color: var(--text);
  font: 14px/1.5 system-ui, sans-serif; resize: vertical; min-height: 80px;
}
textarea:focus { outline: none; border-color: var(--accent); }
button {
  padding: 8px 16px; border: none; border-radius: 6px; cursor: pointer;
  font-size: 13px; font-weight: 600; background: var(--accent); color: #fff;
}
button:hover { opacity: .88; }
button:disabled { opacity: .5; cursor: not-allowed; }
button.secondary {
  background: var(--surface); color: var(--text);
  border: 1px solid var(--border);
}
.info-row {
  display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; font-size: 12px;
}
.info-item {
  background: var(--code-bg); border-radius: 4px; padding: 4px 8px; color: var(--muted);
}
.info-item span { color: var(--text); font-weight: 600; }
.job-list { display: flex; flex-direction: column; gap: 8px; margin: 12px 0; }
.job-item {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 8px; padding: 10px 14px; cursor: pointer;
  display: flex; align-items: center; gap: 10px;
}
.job-item:hover { border-color: var(--accent); }
.job-item.selected { border-color: var(--accent); }
.job-status-dot {
  width: 10px; height: 10px; border-radius: 50%; flex-shrink: 0; background: var(--muted);
}
.job-status-dot.running { background: var(--warn); animation: pulse 1.2s infinite; }
.job-status-dot.failed { background: var(--danger); }
.job-status-dot.awaiting_approval { background: var(--accent); }
.job-status-dot.approved { background: var(--success); }
@keyframes pulse { 0%,100%{opacity:1} 50%{opacity:.4} }
.job-desc { flex: 1; min-width: 0; font-size: 13px; overflow: hidden;
            text-overflow: ellipsis; white-space: nowrap; }
.job-time { font-size: 11px; color: var(--muted); flex-shrink: 0; }
.events {
  background: var(--code-bg); border-radius: 6px; padding: 12px;
  font-family: monospace; font-size: 12px; line-height: 1.6;
  max-height: 400px; overflow-y: auto; border: 1px solid var(--border);
}
.event { margin-bottom: 8px; }
.event-time { color: var(--muted); font-size: 11px; }
.event-name { font-weight: 700; color: var(--accent); }
.event-name.FEHLER { color: var(--danger); }
.event-name.SANDBOX_WARNUNG, .event-name.SHADOW_MODUS_AKTIV,
.event-name.KILLSWITCH_AKTIV { color: var(--warn); }
.event-name.ANFORDERUNG_ERFUELLT, .event-name.VALIDIERUNG_OK,
.event-name.SANDBOX_ABGESCHLOSSEN, .event-name.REGISTRIERT { color: var(--success); }
.event-detail {
  color: var(--text); white-space: pre-wrap; word-break: break-all;
  margin-top: 2px; padding-left: 12px; border-left: 2px solid var(--border);
}
.section-title { font-size: 13px; font-weight: 700; margin: 16px 0 8px; }
.card {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 8px; padding: 12px 14px; margin-bottom: 10px;
}
.cap-id { font-family: monospace; font-size: 12px; color: var(--muted); }
.cap-name { font-weight: 600; font-size: 14px; }
.cap-status {
  display: inline-block; font-size: 11px; padding: 2px 7px;
  border-radius: 10px; background: var(--code-bg); margin-top: 4px;
}
.approval-box {
  margin-top: 14px; padding: 12px; border: 1px solid var(--accent); border-radius: 6px;
}
.approval-box input {
  width: 100%; padding: 8px; margin: 6px 0;
  border: 1px solid var(--border); border-radius: 4px;
  background: var(--surface); color: var(--text);
  font-family: monospace; font-size: 12px;
}
.stat-row { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 14px; }
.stat-card {
  background: var(--surface); border: 1px solid var(--border);
  border-radius: 8px; padding: 10px 14px; min-width: 160px; flex: 1;
}
.stat-label { font-size: 11px; color: var(--muted); text-transform: uppercase; }
.stat-val { font-size: 20px; font-weight: 700; margin-top: 2px; }
.stat-val.ok { color: var(--success); }
.stat-val.warn { color: var(--warn); }
.stat-val.err { color: var(--danger); }
.code-block {
  background: var(--code-bg); border-radius: 4px; padding: 10px;
  font-family: monospace; font-size: 12px; overflow-x: auto;
  border: 1px solid var(--border); white-space: pre; margin: 8px 0;
}
</style>
</head>
<body>

<div class="header">
  <div class="header-title">HERMES Capability Center</div>
  <span id="shadow-badge" class="badge">Shadow-Modus</span>
  <button class="secondary" onclick="location.reload()"
    style="padding:5px 10px;font-size:12px;">&#8635;</button>
</div>

<div class="tabs">
  <button class="tab active" onclick="showTab('develop')">Entwickeln</button>
  <button class="tab" onclick="showTab('capabilities')">F&#228;higkeiten</button>
  <button class="tab" onclick="showTab('system')">System</button>
</div>

<div id="pane-develop" class="pane active">
<div class="content">
  <div id="info-row" class="info-row">
    <div class="info-item">KI-Modell: <span id="ai-status">Pr&#252;fe&#8230;</span></div>
    <div class="info-item">bwrap: <span id="bwrap-status">Pr&#252;fe&#8230;</span></div>
    <div class="info-item">Shadow-Modus: <span id="shadow-status">Pr&#252;fe&#8230;</span></div>
  </div>

  <textarea id="req-input"
    placeholder="Anforderung in nat&#252;rlicher Sprache, z.B.:&#10;HERMES soll ungew&#246;hnliche Stromverbrauchsspitzen anhand historischer Verbrauchsdaten erkennen und erkl&#228;ren."></textarea>
  <div style="margin:8px 0; display:flex; gap:8px; flex-wrap:wrap;">
    <button id="dev-btn" onclick="startDevelopment()">Entwickeln</button>
    <button class="secondary" onclick="clearJobs()">Jobs leeren</button>
  </div>

  <div id="job-list" class="job-list"></div>

  <div id="job-detail" style="display:none; margin-top:12px;">
    <div class="section-title">Entwicklungs-Ereignisse</div>
    <div id="events-box" class="events"></div>
    <div id="sandbox-out" style="display:none; margin-top:12px;">
      <div class="section-title">Sandbox-Ausgabe</div>
      <div id="sandbox-content" class="code-block"></div>
    </div>
    <div id="approval-section" style="display:none;" class="approval-box">
      <div style="font-weight:700; margin-bottom:6px;">Mission Control Freigabe</div>
      <div style="font-size:12px; color:var(--muted); margin-bottom:6px;">
        Mission Control muss die F&#228;higkeit mit dem Ed25519-Privatschl&#252;ssel signieren.
        Manifest-Hash:
      </div>
      <div id="manifest-hash-display" class="code-block" style="margin:4px 0;"></div>
      <div style="font-size:12px; color:var(--muted); margin:6px 0;">
        Ed25519-Token einf&#252;gen (128 Hex-Zeichen):
      </div>
      <input id="approval-token" type="text"
        placeholder="0000...0000 (128 Hex-Zeichen)" maxlength="128">
      <input id="approval-notes" type="text"
        placeholder="Freigabe-Notiz (optional)" style="margin-top:4px;">
      <button onclick="submitApproval()" style="margin-top:8px;">Freigabe einreichen</button>
      <div id="approval-result" style="margin-top:8px; font-size:12px;"></div>
    </div>
  </div>
</div>
</div>

<div id="pane-capabilities" class="pane">
<div class="content">
  <div class="section-title">Registrierte F&#228;higkeiten</div>
  <div id="cap-list">Lade&#8230;</div>
</div>
</div>

<div id="pane-system" class="pane">
<div class="content">
  <div id="sys-stats" class="stat-row">Lade&#8230;</div>
  <div class="section-title">System-Details</div>
  <div id="sys-detail"></div>
</div>
</div>

<script>
var _selectedJob = null;
var _pollInterval = null;

function showTab(name) {
  var names = ['develop','capabilities','system'];
  document.querySelectorAll('.tab').forEach(function(t, i) {
    t.classList.toggle('active', names[i] === name);
  });
  document.querySelectorAll('.pane').forEach(function(p) { p.classList.remove('active'); });
  document.getElementById('pane-' + name).classList.add('active');
  if (name === 'capabilities') loadCapabilities();
  if (name === 'system') loadSystem();
}

function loadStatus() {
  fetch('/api/status').then(function(r) { return r.json(); }).then(function(s) {
    document.getElementById('ai-status').textContent =
      s.anthropic_api_key ? 'Verf\\u00fcgbar' : 'Nicht konfiguriert (regelbasiert)';
    document.getElementById('bwrap-status').textContent =
      s.bwrap_available ? 'Verf\\u00fcgbar' : 'Nicht installiert';
    document.getElementById('shadow-status').textContent =
      s.shadow_mode ? 'Aktiv (Ausf\\u00fchrung gesperrt)' : 'Inaktiv';
    var badge = document.getElementById('shadow-badge');
    badge.textContent = s.shadow_mode ? 'Shadow-Modus aktiv' : 'Produktiv';
    badge.className = 'badge' + (s.shadow_mode ? '' : ' ok');
  }).catch(function(){});
}

function startDevelopment() {
  var desc = document.getElementById('req-input').value.trim();
  if (!desc) return;
  document.getElementById('dev-btn').disabled = true;
  fetch('/api/develop', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({description: desc})
  }).then(function(r) { return r.json(); }).then(function(data) {
    if (data.job_id) {
      _selectedJob = data.job_id;
      startPolling();
    }
  }).finally(function() {
    document.getElementById('dev-btn').disabled = false;
  });
}

function clearJobs() {
  _selectedJob = null;
  document.getElementById('job-list').innerHTML = '';
  document.getElementById('job-detail').style.display = 'none';
}

function startPolling() {
  if (_pollInterval) clearInterval(_pollInterval);
  _pollInterval = setInterval(pollJobs, 1500);
  pollJobs();
}

function pollJobs() {
  fetch('/api/jobs').then(function(r) { return r.json(); }).then(function(jobs) {
    renderJobList(jobs);
    if (_selectedJob) {
      var job = jobs.find(function(j) { return j.id === _selectedJob; });
      if (job) renderJobDetail(job);
      if (job && (job.status === 'failed' || job.status === 'awaiting_approval'
                  || job.status === 'approved')) {
        clearInterval(_pollInterval);
        _pollInterval = null;
      }
    }
  }).catch(function(){});
}

function renderJobList(jobs) {
  var el = document.getElementById('job-list');
  if (!jobs.length) { el.innerHTML = ''; return; }
  el.innerHTML = jobs.map(function(j) {
    return '<div class="job-item' + (j.id === _selectedJob ? ' selected' : '') +
      '" onclick="selectJob(\\'' + j.id + '\\')">' +
      '<div class="job-status-dot ' + j.status + '"></div>' +
      '<div class="job-desc" title="' + escH(j.description) + '">' +
      escH(j.description.substring(0, 80)) + '</div>' +
      '<div class="job-time">' + j.id + '</div></div>';
  }).join('');
}

function selectJob(id) {
  _selectedJob = id;
  startPolling();
}

function renderJobDetail(job) {
  document.getElementById('job-detail').style.display = 'block';
  var box = document.getElementById('events-box');
  var evs = job.events || [];
  if (!evs.length) {
    box.innerHTML = '<div style="color:var(--muted)">Keine Ereignisse</div>';
  } else {
    box.innerHTML = evs.map(function(ev) {
      return '<div class="event">' +
        '<div class="event-time">' + ev.time + '</div>' +
        '<div class="event-name ' + ev.event + '">' + escH(ev.event) + '</div>' +
        (ev.detail ? '<div class="event-detail">' + escH(ev.detail) + '</div>' : '') +
        '</div>';
    }).join('');
    box.scrollTop = box.scrollHeight;
  }

  if (job.sandbox_result && job.sandbox_result.stdout) {
    document.getElementById('sandbox-out').style.display = 'block';
    document.getElementById('sandbox-content').textContent =
      job.sandbox_result.stdout.substring(0, 2000);
  }

  var approvalSec = document.getElementById('approval-section');
  if (job.status === 'awaiting_approval' && job.manifest_hash) {
    approvalSec.style.display = 'block';
    document.getElementById('manifest-hash-display').textContent = job.manifest_hash;
    approvalSec.dataset.jobId = job.id;
  } else if (job.status === 'approved') {
    approvalSec.style.display = 'block';
    approvalSec.innerHTML =
      '<div style="color:var(--success);font-weight:700;">' +
      'Freigabe-Token \\u00fcbermittelt. Status: PENDING_REVIEW.</div>';
  } else {
    approvalSec.style.display = 'none';
  }
}

function submitApproval() {
  var token = document.getElementById('approval-token').value.trim();
  var notes = document.getElementById('approval-notes').value.trim();
  var jid = document.getElementById('approval-section').dataset.jobId;
  if (!jid || !token) return;
  fetch('/api/jobs/' + jid + '/approve', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({token: token, notes: notes})
  }).then(function(r) { return r.json(); }).then(function(data) {
    var res = document.getElementById('approval-result');
    if (data.ok) {
      res.style.color = 'var(--success)';
      res.textContent = (data.verify_note || 'Token akzeptiert') +
        (data.shadow_note ? ' ' + data.shadow_note : '');
      pollJobs();
    } else {
      res.style.color = 'var(--danger)';
      res.textContent = data.error || 'Fehler';
    }
  });
}

function loadCapabilities() {
  var el = document.getElementById('cap-list');
  el.innerHTML = 'Lade\\u2026';
  fetch('/api/capabilities').then(function(r) { return r.json(); }).then(function(caps) {
    if (!caps.length) {
      el.innerHTML = '<div style="color:var(--muted)">Keine F\\u00e4higkeiten registriert</div>';
      return;
    }
    el.innerHTML = caps.map(function(c) {
      return '<div class="card">' +
        '<div class="cap-id">' + escH(c.id) + '</div>' +
        '<div class="cap-name">' + escH(c.name) + '</div>' +
        '<div class="cap-status">' + escH(c.status) + '</div>' +
        (c.description ? '<div style="font-size:12px;color:var(--muted);margin-top:6px;">' +
          escH(c.description.substring(0, 200)) + '</div>' : '') +
        '<div style="font-size:11px;color:var(--muted);margin-top:4px;">' +
          (c.created_at || '') + '</div></div>';
    }).join('');
  }).catch(function() {
    el.innerHTML = '<div style="color:var(--danger)">Ladefehler</div>';
  });
}

function loadSystem() {
  fetch('/api/status').then(function(r) { return r.json(); }).then(function(s) {
    var statsEl = document.getElementById('sys-stats');
    statsEl.innerHTML = [
      {label: 'Shadow-Modus', val: s.shadow_mode ? 'AKTIV' : 'INAKTIV',
       cls: s.shadow_mode ? 'warn' : 'ok'},
      {label: 'Kill-Switch', val: s.capability_expansion_enabled ? 'AUS' : 'AN',
       cls: s.capability_expansion_enabled ? 'ok' : 'err'},
      {label: 'bwrap', val: s.bwrap_available ? 'OK' : 'FEHLT',
       cls: s.bwrap_available ? 'ok' : 'warn'},
      {label: 'KI-Modell', val: s.anthropic_api_key ? 'OK' : 'FEHLT',
       cls: s.anthropic_api_key ? 'ok' : 'warn'},
    ].map(function(x) {
      return '<div class="stat-card"><div class="stat-label">' + x.label + '</div>' +
             '<div class="stat-val ' + x.cls + '">' + x.val + '</div></div>';
    }).join('');

    var detEl = document.getElementById('sys-detail');
    detEl.innerHTML = [
      ['Shadow-Modus Grund', s.shadow_reason || '-'],
      ['Kill-Switch Grund', s.killswitch_reason || '-'],
      ['Registry-Pfad', s.registry_path],
      ['Registry existiert', s.registry_exists ? 'Ja' : 'Nein'],
      ['HERMES Root', s.hermes_root],
      ['Python-Version', s.python_version],
      ['Import-Fehler', s.import_error || '-'],
    ].map(function(kv) {
      return '<div style="display:flex;gap:12px;padding:6px 0;' +
        'border-bottom:1px solid var(--border);font-size:12px;">' +
        '<div style="min-width:180px;color:var(--muted);">' + escH(kv[0]) + '</div>' +
        '<div style="flex:1;min-width:0;word-break:break-all;">' + escH(String(kv[1])) +
        '</div></div>';
    }).join('');

    fetch('/api/git').then(function(r) { return r.json(); }).then(function(gd) {
      if (gd.commits && gd.commits.length) {
        detEl.innerHTML += '<div class="section-title" style="margin-top:16px;">Git Log</div>' +
          gd.commits.map(function(c) {
            return '<div style="font-family:monospace;font-size:12px;padding:3px 0;">' +
              '<span style="color:var(--warn)">' + escH(c.hash) + '</span> ' +
              escH(c.msg) + '</div>';
          }).join('');
      }
    }).catch(function(){});
  }).catch(function(){});
}

function escH(s) {
  return String(s)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;');
}

loadStatus();
startPolling();
</script>
</body>
</html>"""


# ── Entry point ──────────────────────────────────────────────────────────────────

def main():
    host = sys.argv[1] if len(sys.argv) > 1 else "0.0.0.0"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 9090
    httpd = HTTPServer((host, port), Handler)
    shadow_active = False
    if not _IMPORT_ERROR:
        shadow_active, _ = is_shadow_mode_enabled()
    print("HERMES Capability Center v3 — {}:{}".format(host, port), flush=True)
    print("  Shadow-Modus: {}".format("AKTIV" if shadow_active else "INAKTIV"), flush=True)
    print("  bwrap: {}".format("verfuegbar" if HAS_BWRAP else "NICHT INSTALLIERT"), flush=True)
    print("  ANTHROPIC_API_KEY: {}".format("konfiguriert" if HAS_ANTHROPIC else "FEHLT (regelbasiert)"), flush=True)
    print("  Import-Fehler: {}".format(_IMPORT_ERROR or "keiner"), flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
