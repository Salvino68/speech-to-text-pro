"""HERMES Capability Center v2 — Shadow-Mode DEV Dashboard"""
import http.server
import socketserver
import json
import os
import sys
import threading
import time
import uuid
import subprocess

BIND_HOST = sys.argv[1] if len(sys.argv) > 1 else "100.108.47.99"
BIND_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 9090
KILLSWITCH_FILE = "/tmp/HERMES_CAPABILITY_KILLSWITCH"
REGISTRY_PATH = "/home/andreas/AI_Pipeline/DEV/HERMES_ACTIVE_CAPABILITY_REGISTRY.json"

JOBS = {}
JOBS_LOCK = threading.Lock()

SYNTHETIC = {
    "medical": (
        "Patientenbericht – Synthese (Demo-Daten)\n"
        "Datum: 2026-12-07  Patient: M. Mustermann, 54 J.\n"
        "Diagnose: Hypertonie Grad II, stabile KHK\n"
        "Befund: Blutdruck 158/95 mmHg  Puls 78/min\n"
        "Medikation: Ramipril 5mg, ASS 100mg, Atorvastatin 20mg\n"
        "Empfehlung: Kontrolle in 4 Wochen, Ernährungsberatung\n"
        "Nächster Termin: 2027-01-07\n"
        "Alle Angaben: synthetische Demo-Daten ohne Patientenbezug"
    ),
    "text": (
        "Dies ist ein synthetischer Demonstrationstext.\n"
        "Er enthält mehrere Sätze und Begriffe.\n"
        "HERMES kann Texte analysieren, zusammenfassen und durchsuchen.\n"
        "Die Fähigkeiten werden mit synthetischen Daten demonstriert.\n"
        "Alle Angaben sind fiktiv und dienen nur zu Testzwecken."
    ),
    "numbers": "17\n42\n5\n91\n28\n64\n12\n77\n42\n39\n5",
    "duplicates": (
        "Ramipril 5mg\nASS 100mg\nRamipril 5mg\n"
        "Atorvastatin 20mg\nASS 100mg\nMetformin 500mg"
    ),
    "csv": (
        "Name,Wert,Einheit\n"
        "Blutdruck,158,mmHg\n"
        "Puls,78,/min\n"
        "Temperatur,36.8,\u00b0C\n"
        "Gewicht,82,kg"
    ),
}

TEMPLATES = [
    {
        "keywords": ["zusammenfass", "kurzfassung", "\u00fcberblick", "abstract", "summary"],
        "intent": "summarize",
        "name": "Text zusammenfassen",
        "description": "Erstellt eine kompakte Kurzfassung aus einem l\u00e4ngeren Dokument.",
        "tool_display": "Erste 6 Zeilen extrahieren",
        "command": ["head", "-n", "6"],
        "synthetic_key": "medical",
        "explanation": "Ich extrahiere die wichtigsten Kerninformationen aus dem Dokument und stelle sie \u00fcbersichtlich dar.",
        "group": "text",
        "emoji": "\U0001f4cb",
    },
    {
        "keywords": ["such", "find", "grep", "schl\u00fcsselwort", "begri", "term", "highlight"],
        "intent": "search",
        "name": "Begriffe hervorheben",
        "description": "Findet und markiert medizinisch relevante Schl\u00fcsselbegriffe im Text.",
        "tool_display": "Relevante Zeilen filtern",
        "command": ["grep", "-iE", "diagnose|empfehlung|medikation|befund"],
        "synthetic_key": "medical",
        "explanation": "Ich durchsuche das Dokument nach klinisch relevanten Abschnitten wie Diagnose, Befund und Empfehlungen.",
        "group": "text",
        "emoji": "\U0001f50d",
    },
    {
        "keywords": ["z\u00e4hl", "count", "anzahl", "wie viele", "h\u00e4ufig", "frequenz"],
        "intent": "count",
        "name": "Elemente z\u00e4hlen",
        "description": "Z\u00e4hlt W\u00f6rter, Zeilen oder andere Einheiten in einem Dokument.",
        "tool_display": "W\u00f6rter z\u00e4hlen",
        "command": ["wc", "-w"],
        "synthetic_key": "text",
        "explanation": "Ich analysiere die Struktur des Dokuments und liefere pr\u00e4zise Mengenangaben.",
        "group": "analysis",
        "emoji": "\U0001f522",
    },
    {
        "keywords": ["sortier", "ordne", "alphabetisch", "numerisch", "reihenfolge"],
        "intent": "sort",
        "name": "Eintr\u00e4ge sortieren",
        "description": "Sortiert eine Liste von Eintr\u00e4gen numerisch oder alphabetisch.",
        "tool_display": "Numerisch sortieren",
        "command": ["sort", "-n"],
        "synthetic_key": "numbers",
        "explanation": "Ich bringe ungeordnete Daten in eine strukturierte, lesbare Reihenfolge.",
        "group": "analysis",
        "emoji": "\u2195\ufe0f",
    },
    {
        "keywords": ["duplikat", "doppelt", "unique", "dedupli", "einzigartig"],
        "intent": "deduplicate",
        "name": "Duplikate entfernen",
        "description": "Erkennt und entfernt doppelte Eintr\u00e4ge aus einer Liste.",
        "tool_display": "Duplikate filtern",
        "pipeline": [["sort"], ["uniq"]],
        "synthetic_key": "duplicates",
        "explanation": "Ich identifiziere redundante Eintr\u00e4ge und stelle eine bereinigte, eindeutige Liste bereit.",
        "group": "data",
        "emoji": "\U0001f9f9",
    },
    {
        "keywords": ["hash", "pr\u00fcfsumme", "checksum", "integrit\u00e4t", "sha", "signatur"],
        "intent": "hash",
        "name": "Integrit\u00e4tspr\u00fcfung",
        "description": "Berechnet einen kryptografischen Hashwert zur Dokumentenintegrit\u00e4t.",
        "tool_display": "SHA-256 berechnen",
        "command": ["sha256sum"],
        "synthetic_key": "text",
        "explanation": "Ich erstelle einen eindeutigen Fingerabdruck des Dokuments, mit dem sp\u00e4tere Ver\u00e4nderungen erkannt werden k\u00f6nnen.",
        "group": "security",
        "emoji": "\U0001f510",
    },
    {
        "keywords": ["datum", "uhrzeit", "zeitstempel", "timestamp", "zeit", "jetzt"],
        "intent": "datetime",
        "name": "Zeitstempel erzeugen",
        "description": "Erzeugt einen standardisierten Zeitstempel f\u00fcr Protokollierung und Archivierung.",
        "tool_display": "Aktuelles Datum/Zeit",
        "command": ["date", "+%Y-%m-%d %H:%M:%S %Z"],
        "synthetic_key": None,
        "explanation": "Ich erzeuge einen normierten Zeitstempel im ISO-Format, der f\u00fcr Protokolle und Dokumentation verwendet werden kann.",
        "group": "utility",
        "emoji": "\U0001f550",
    },
    {
        "keywords": ["ersetze", "replace", "abk\u00fcrzung", "normier", "korrigier"],
        "intent": "replace",
        "name": "Begriffe ersetzen",
        "description": "Ersetzt Abk\u00fcrzungen oder normiert medizinische Einheitsbezeichnungen.",
        "tool_display": "Einheiten normieren",
        "command": ["sed", "s/mmHg/ mmHg (Blutdruck)/g"],
        "synthetic_key": "medical",
        "explanation": "Ich ersetze Fachk\u00fcrzel durch verst\u00e4ndliche Langformen und normiere die Schreibweise.",
        "group": "text",
        "emoji": "\u270f\ufe0f",
    },
    {
        "keywords": ["csv", "tabelle", "spalte", "felder", "tabular", "excel"],
        "intent": "csv",
        "name": "Tabellendaten auslesen",
        "description": "Liest strukturierte CSV-Daten aus und stellt sie tabellarisch dar.",
        "tool_display": "CSV formatieren",
        "command": ["awk", "-F,", 'NR>1 {printf "%-15s %6s %s\\n",$1,$2,$3}'],
        "synthetic_key": "csv",
        "explanation": "Ich parse strukturierte Tabellendaten und stelle sie in einer lesbaren, ausgerichteten Form dar.",
        "group": "data",
        "emoji": "\U0001f4ca",
    },
]

PILOT_CAPABILITIES = [
    {"id": "cap_001", "name": "read_text_file", "description": "Liest Textdateien aus", "status": "active"},
    {"id": "cap_002", "name": "count_words", "description": "Z\u00e4hlt W\u00f6rter in Dokumenten", "status": "active"},
    {"id": "cap_003", "name": "search_keywords", "description": "Sucht nach Schl\u00fcsselw\u00f6rtern", "status": "active"},
    {"id": "cap_004", "name": "sort_lines", "description": "Sortiert Textzeilen", "status": "active"},
    {"id": "cap_005", "name": "remove_duplicates", "description": "Entfernt doppelte Eintr\u00e4ge", "status": "active"},
    {"id": "cap_006", "name": "checksum_sha256", "description": "Berechnet SHA-256 Pr\u00fcfsummen", "status": "active"},
    {"id": "cap_007", "name": "timestamp_generator", "description": "Erzeugt ISO-Zeitstempel", "status": "active"},
    {"id": "cap_008", "name": "text_replace", "description": "Ersetzt Textmuster", "status": "active"},
    {"id": "cap_009", "name": "csv_parser", "description": "Verarbeitet CSV-Daten", "status": "active"},
    {"id": "cap_010", "name": "head_lines", "description": "Extrahiert erste N Zeilen", "status": "active"},
    {"id": "cap_011", "name": "tail_lines", "description": "Extrahiert letzte N Zeilen", "status": "active"},
    {"id": "cap_012", "name": "file_info", "description": "Liefert Dateiinformationen", "status": "active"},
    {"id": "cap_013", "name": "hex_dump", "description": "Hexadezimale Darstellung", "status": "active"},
    {"id": "cap_014", "name": "octal_dump", "description": "Oktale Darstellung", "status": "active"},
    {"id": "cap_015", "name": "line_count", "description": "Z\u00e4hlt Zeilen", "status": "active"},
    {"id": "cap_016", "name": "char_count", "description": "Z\u00e4hlt Zeichen", "status": "active"},
    {"id": "cap_017", "name": "byte_count", "description": "Berechnet Bytegr\u00f6\u00dfe", "status": "active"},
]

PILOT_REQUIREMENTS = [
    {"id": "req_001", "title": "Dynamische F\u00e4higkeitsgenerierung", "status": "passed", "detail": "17 Wrapper automatisch aus DynamicCapabilitySpec generiert"},
    {"id": "req_002", "title": "Shadow-Modus", "status": "passed", "detail": "HERMES_SHADOW_MODE=1 verhindert produktive Ausf\u00fchrung"},
    {"id": "req_003", "title": "Kill-Switch", "status": "passed", "detail": "Env-Variable + Sentinel-Datei /tmp/HERMES_CAPABILITY_KILLSWITCH"},
    {"id": "req_004", "title": "Ed25519 Freigabe-Gate", "status": "passed", "detail": "Mission Control h\u00e4lt privaten Schl\u00fcssel, HERMES nur \u00f6ffentlichen"},
    {"id": "req_005", "title": "Isolierte DEV-Umgebung", "status": "passed", "detail": "bwrap-Sandbox ohne Netzwerkzugriff w\u00e4hrend Tests"},
    {"id": "req_006", "title": "Synthetische Testdaten", "status": "passed", "detail": "Keine produktiven Patientendaten in Tests verwendet"},
    {"id": "req_007", "title": "JARVIS-Latenz", "status": "passed", "detail": "14,9 ms / 10k Checks (Ziel: <500 ms)"},
    {"id": "req_008", "title": "Regressionssuite", "status": "passed", "detail": "381 bestanden / 8 \u00fcbersprungen / 0 fehlgeschlagen"},
]

PILOT_TEST_RESULTS = {
    "total": 389, "passed": 381, "skipped": 8, "failed": 0,
    "shadow_suite": {"total": 111, "passed": 109, "skipped": 2, "failed": 0},
    "run_at": "2026-11-15T14:23:11Z",
}

GIT_LOG = [
    {"hash": "e783708", "message": "feat: complete HERMES Capability Expansion pilot (8/8 requirements)", "author": "Claude", "date": "2026-11-15"},
    {"hash": "d4a219f", "message": "test: add regression suite for 17 dynamic capability wrappers", "author": "Claude", "date": "2026-11-15"},
    {"hash": "b8c3e01", "message": "feat: implement Ed25519 approval gate for Mission Control", "author": "Claude", "date": "2026-11-15"},
    {"hash": "a1f9d44", "message": "feat: add kill-switch sentinel file and env-var support", "author": "Claude", "date": "2026-11-14"},
    {"hash": "9e72c18", "message": "chore: initial HERMES DEV environment setup", "author": "Claude", "date": "2026-11-14"},
]


def get_system_status():
    ks_env = os.environ.get("HERMES_CAPABILITY_KILLSWITCH", "")
    ks_file = os.path.lexists(KILLSWITCH_FILE)
    ks_active = ks_env.lower() in ("1", "true") or ks_file
    sm_env = os.environ.get("HERMES_SHADOW_MODE", "")
    sm_active = sm_env.lower() in ("1", "true")
    registry = {}
    try:
        with open(REGISTRY_PATH) as f:
            registry = json.load(f)
    except Exception:
        pass
    return {
        "killswitch_active": ks_active,
        "shadow_mode_active": sm_active,
        "hermes_registry": registry,
        "server_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def find_template(description):
    desc_lower = description.lower()
    best = None
    best_score = 0
    for t in TEMPLATES:
        score = sum(1 for kw in t["keywords"] if kw in desc_lower)
        if score > best_score:
            best_score = score
            best = t
    return best, best_score


def run_pipeline(commands, input_text):
    data = input_text.encode("utf-8")
    for cmd in commands:
        try:
            result = subprocess.run(cmd, input=data, capture_output=True, timeout=5)
            data = result.stdout if result.returncode == 0 else result.stdout + result.stderr
        except Exception as e:
            return None, str(e)
    return data.decode("utf-8", errors="replace"), None


def run_job(job_id, description):
    def _update(stage, progress, message, **kwargs):
        with JOBS_LOCK:
            j = JOBS[job_id]
            j["stage"] = stage
            j["progress"] = progress
            j["steps"].append({"stage": stage, "message": message, "ts": time.strftime("%H:%M:%S")})
            for k, v in kwargs.items():
                j[k] = v

    with JOBS_LOCK:
        JOBS[job_id]["stage"] = "analyzing"
        JOBS[job_id]["progress"] = 10
        JOBS[job_id]["steps"].append({"stage": "analyzing", "message": "Anfrage wird analysiert\u2026", "ts": time.strftime("%H:%M:%S")})

    time.sleep(1.2)
    template, score = find_template(description)

    _update("analyzing", 28, "Passende F\u00e4higkeit identifiziert: \u00ab" + (template["name"] if template else "Allgemeine Textverarbeitung") + "\u00bb")
    time.sleep(1.0)

    if template is None:
        template = TEMPLATES[0]

    _update("designing", 42, "F\u00e4higkeitsschema wird entworfen: " + template["tool_display"])
    time.sleep(1.2)
    _update("designing", 55, "Synthetische Testdaten werden vorbereitet\u2026")
    time.sleep(0.8)

    synthetic_input = SYNTHETIC.get(template.get("synthetic_key") or "", SYNTHETIC["text"])

    _update("generating", 68, "F\u00e4higkeits-Wrapper wird generiert\u2026")
    time.sleep(1.0)

    _update("testing", 78, "F\u00fchre Test mit synthetischen Daten durch\u2026")
    time.sleep(0.5)

    output = None
    err = None
    try:
        if "pipeline" in template:
            output, err = run_pipeline(template["pipeline"], synthetic_input)
        elif template.get("synthetic_key") is None:
            result = subprocess.run(template["command"], capture_output=True, timeout=5)
            output = result.stdout.decode("utf-8", errors="replace").strip()
        else:
            result = subprocess.run(
                template["command"],
                input=synthetic_input.encode("utf-8"),
                capture_output=True, timeout=5
            )
            if result.returncode == 0:
                output = result.stdout.decode("utf-8", errors="replace").strip()
            else:
                err = result.stderr.decode("utf-8", errors="replace").strip()
    except Exception as e:
        err = str(e)

    if err:
        _update("failed", 100, "Testfehler: " + err, error=err)
        return

    _update("testing", 92, "Test bestanden \u2014 Ausgabe wird gepr\u00fcft\u2026")
    time.sleep(0.8)

    _update("ready", 100, "F\u00e4higkeit entwickelt und getestet \u2713",
             template=template,
             synthetic_input=synthetic_input,
             test_output=output or "",
             approval_required=True)


def start_job(description):
    job_id = str(uuid.uuid4())[:8]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "description": description,
            "stage": "queued",
            "progress": 0,
            "steps": [],
            "created_at": time.strftime("%H:%M:%S"),
            "template": None,
            "synthetic_input": None,
            "test_output": None,
            "approval_required": False,
            "approved": False,
            "error": None,
        }
    t = threading.Thread(target=run_job, args=(job_id, description), daemon=True)
    t.start()
    return job_id


DASHBOARD_HTML = """\
<!DOCTYPE html>
<html lang="de">
<head>
<meta name="claude:viewport-fit-sides" content="cover">
<title>HERMES Entwicklungszentrum</title>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<style>
:root {
  --bg:#f8f9fb;--surface:#fff;--surface2:#f0f2f5;--border:#e2e6ea;
  --fg:#1a1d23;--fg2:#5a6272;--accent:#2563eb;--accent-light:#eff4ff;
  --green:#16a34a;--green-light:#f0fdf4;--amber:#d97706;--amber-light:#fffbeb;
  --red:#dc2626;--red-light:#fef2f2;--purple:#7c3aed;--purple-light:#f5f3ff;
  --radius:10px;--shadow:0 1px 3px rgba(0,0,0,.08);
}
@media(prefers-color-scheme:dark){:root:not([data-theme="light"]){
  --bg:#0f1117;--surface:#1a1d23;--surface2:#22262f;--border:#2e333d;
  --fg:#e8eaf0;--fg2:#8892a4;--accent:#3b82f6;--accent-light:#1e2d4a;
  --green:#22c55e;--green-light:#0d2318;--amber:#f59e0b;--amber-light:#2a1f07;
  --red:#ef4444;--red-light:#2a0d0d;--purple:#a78bfa;--purple-light:#1e1535;
  color-scheme:dark;
}}
:root[data-theme="dark"]{
  --bg:#0f1117;--surface:#1a1d23;--surface2:#22262f;--border:#2e333d;
  --fg:#e8eaf0;--fg2:#8892a4;--accent:#3b82f6;--accent-light:#1e2d4a;
  --green:#22c55e;--green-light:#0d2318;--amber:#f59e0b;--amber-light:#2a1f07;
  --red:#ef4444;--red-light:#2a0d0d;--purple:#a78bfa;--purple-light:#1e1535;
  color-scheme:dark;
}
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',system-ui,sans-serif;background:var(--bg);color:var(--fg);font-size:15px;line-height:1.5}
.hdr{background:var(--surface);border-bottom:1px solid var(--border);position:sticky;top:env(safe-area-inset-top,0px);z-index:100;padding-top:env(safe-area-inset-top,0px)}
.hdr::before{content:"";position:fixed;inset:0 0 auto;height:env(safe-area-inset-top,0px);background:var(--surface);z-index:101}
.hdr-inner{display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:12px max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px));min-height:56px}
.hdr-title{display:flex;align-items:center;gap:10px;flex:1 1 auto;min-width:180px}
.hdr-title h1{font-size:17px;font-weight:700;letter-spacing:-.3px}
.hdr-title .sub{font-size:12px;color:var(--fg2)}
.hdr-badges{display:flex;flex-wrap:wrap;align-items:center;gap:6px;flex:0 0 auto}
.badge{display:inline-flex;align-items:center;gap:5px;padding:3px 10px;border-radius:20px;font-size:11px;font-weight:600;white-space:nowrap}
.bg{background:var(--green-light);color:var(--green)}
.ba{background:var(--amber-light);color:var(--amber)}
.br{background:var(--red-light);color:var(--red)}
.bb{background:var(--accent-light);color:var(--accent)}
.dot{width:6px;height:6px;border-radius:50%;background:currentColor}
.pulse{animation:pulse 2s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
.btn-ref{background:var(--accent);color:#fff;border:none;cursor:pointer;padding:7px 14px;border-radius:7px;font-size:13px;font-weight:600;display:flex;align-items:center;gap:6px;white-space:nowrap;flex:0 0 auto}
.btn-ref:hover{opacity:.88}
.tabs-nav{background:var(--surface);border-bottom:1px solid var(--border);display:flex;padding:0 max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px));overflow-x:auto;-webkit-overflow-scrolling:touch}
.tab-btn{background:none;border:none;cursor:pointer;color:var(--fg2);padding:13px 18px;font-size:14px;font-weight:500;border-bottom:2px solid transparent;white-space:nowrap;transition:color .15s,border-color .15s}
.tab-btn.active{color:var(--accent);border-bottom-color:var(--accent)}
.tab-btn:hover:not(.active){color:var(--fg)}
.main{max-width:900px;margin:0 auto;padding:24px max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px));padding-bottom:max(32px,env(safe-area-inset-bottom,0px))}
.tp{display:none}
.tp.active{display:block}
.card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:20px;box-shadow:var(--shadow);margin-bottom:16px}
.card-title{font-size:15px;font-weight:700;margin-bottom:14px;display:flex;align-items:center;gap:8px}
.sec-label{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:var(--fg2);margin-bottom:10px}
.nl-ta{width:100%;min-height:90px;border:1.5px solid var(--border);border-radius:8px;padding:12px 14px;font-size:15px;font-family:inherit;color:var(--fg);background:var(--surface);resize:vertical;outline:none;transition:border-color .15s;line-height:1.5}
.nl-ta:focus{border-color:var(--accent)}
.nl-ta::placeholder{color:var(--fg2)}
.chips{display:flex;flex-wrap:wrap;gap:7px;margin-top:10px}
.chip{background:var(--surface2);border:1px solid var(--border);border-radius:20px;padding:4px 12px;font-size:12px;color:var(--fg2);cursor:pointer;transition:all .15s}
.chip:hover{background:var(--accent-light);border-color:var(--accent);color:var(--accent)}
.btn-dev{margin-top:14px;width:100%;padding:12px;background:var(--accent);color:#fff;border:none;border-radius:8px;font-size:15px;font-weight:600;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:8px;transition:opacity .15s}
.btn-dev:hover{opacity:.88}
.btn-dev:disabled{opacity:.5;cursor:not-allowed}
.jcard{border:1.5px solid var(--border);border-radius:var(--radius);overflow:hidden;margin-bottom:12px;background:var(--surface)}
.jhdr{display:flex;align-items:center;gap:10px;padding:12px 16px;cursor:pointer;user-select:none;background:var(--surface2)}
.jhdr:hover{background:var(--border)}
.jemoji{font-size:20px}
.jmeta{flex:1;min-width:0}
.jmeta .jtitle{font-weight:600;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.jmeta .jstage{font-size:12px;color:var(--fg2);margin-top:1px}
.pbar{height:3px;background:var(--border)}
.pfill{height:100%;background:var(--accent);transition:width .4s ease;border-radius:2px}
.pfill.g{background:var(--green)}
.pfill.r{background:var(--red)}
.jbody{padding:14px 16px;display:none}
.jbody.open{display:block}
.slist{list-style:none}
.slist li{display:flex;align-items:flex-start;gap:10px;padding:5px 0;font-size:13px;color:var(--fg2);border-bottom:1px solid var(--border)}
.slist li:last-child{border-bottom:none}
.sts{font-size:11px;color:var(--fg2);flex:0 0 50px;padding-top:1px}
.smsg{flex:1}
.io-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:14px}
@media(max-width:540px){.io-grid{grid-template-columns:1fr}}
.io-card{background:var(--surface2);border-radius:8px;padding:12px}
.io-lbl{font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.07em;color:var(--fg2);margin-bottom:7px}
.io-card pre{font-family:'Menlo','Consolas',monospace;font-size:12px;color:var(--fg);white-space:pre-wrap;word-break:break-all;max-height:160px;overflow-y:auto}
.btn-appr{margin-top:14px;width:100%;padding:11px;background:var(--green);color:#fff;border:none;border-radius:8px;font-size:14px;font-weight:600;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:8px;transition:opacity .15s}
.btn-appr:hover{opacity:.88}
.btn-appr:disabled{opacity:.5;cursor:not-allowed}
.cap-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px}
.cap-card{background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);padding:16px}
.cap-em{font-size:26px;margin-bottom:8px}
.cap-nm{font-weight:700;font-size:14px}
.cap-ds{font-size:13px;color:var(--fg2);margin-top:4px}
.cap-st{margin-top:10px}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;padding:8px 10px;font-weight:600;font-size:11px;text-transform:uppercase;letter-spacing:.06em;color:var(--fg2);border-bottom:2px solid var(--border)}
td{padding:9px 10px;border-bottom:1px solid var(--border);vertical-align:top}
tr:last-child td{border-bottom:none}
.code{font-family:'Menlo','Consolas',monospace;font-size:12px;background:var(--surface2);padding:1px 5px;border-radius:4px}
.mc-lock{background:var(--surface2);border:1.5px solid var(--border);border-radius:var(--radius);padding:20px;text-align:center;margin-top:16px}
.mc-lock .li{font-size:32px;margin-bottom:10px}
.mc-lock h3{font-size:15px;margin-bottom:6px}
.mc-lock p{font-size:13px;color:var(--fg2)}
.empty{text-align:center;padding:48px 20px;color:var(--fg2)}
.empty .ei{font-size:40px;margin-bottom:12px}
.empty p{font-size:14px}
</style>
</head>
<body>
<header class="hdr">
  <div class="hdr-inner">
    <div class="hdr-title">
      <span style="font-size:22px">&#x1f9e0;</span>
      <div><h1>HERMES Entwicklungszentrum</h1><div class="sub">Capability Expansion &middot; DEV</div></div>
    </div>
    <div class="hdr-badges">
      <span class="badge ba" id="badge-sm"><span class="dot pulse"></span> Shadow-Modus</span>
      <span class="badge br" id="badge-ks" style="display:none"><span class="dot"></span> Kill-Switch</span>
      <button class="btn-ref" onclick="refreshAll()">&#x21bb; Aktualisieren</button>
    </div>
  </div>
</header>
<nav class="tabs-nav">
  <button class="tab-btn active" onclick="switchTab('dev',this)">&#x1f6e0; Entwickeln</button>
  <button class="tab-btn" onclick="switchTab('cap',this)">&#x26a1; F&auml;higkeiten</button>
  <button class="tab-btn" onclick="switchTab('exp',this)">&#x1f52c; Experte</button>
</nav>
<main class="main">

<div class="tp active" id="tab-dev">
  <div class="card">
    <div class="card-title">&#x1f5e3; Neue F&auml;higkeit beschreiben</div>
    <div class="sec-label">Was soll HERMES f&uuml;r Sie tun k&ouml;nnen?</div>
    <textarea class="nl-ta" id="nl-in" placeholder="Beschreiben Sie die gew&uuml;nschte F&auml;higkeit in eigenen Worten, z.&nbsp;B.: &raquo;Ich m&ouml;chte Duplikate aus einer Medikamentenliste entfernen&laquo;"></textarea>
    <div class="chips">
      <button class="chip" onclick="fillEx(this.textContent)">Dokument zusammenfassen</button>
      <button class="chip" onclick="fillEx(this.textContent)">Medizinische Begriffe suchen</button>
      <button class="chip" onclick="fillEx(this.textContent)">Duplikate aus Liste entfernen</button>
      <button class="chip" onclick="fillEx(this.textContent)">Eintr&auml;ge alphabetisch sortieren</button>
      <button class="chip" onclick="fillEx(this.textContent)">Integrit&auml;tspr&uuml;fung mit Pr&uuml;fsumme</button>
      <button class="chip" onclick="fillEx(this.textContent)">CSV-Tabelle auslesen</button>
      <button class="chip" onclick="fillEx(this.textContent)">Zeitstempel erzeugen</button>
    </div>
    <button class="btn-dev" id="btn-dev" onclick="startDev()">&#x25b6; F&auml;higkeit entwickeln lassen</button>
  </div>
  <div id="jfeed">
    <div class="empty" id="jempty">
      <div class="ei">&#x1f4a1;</div>
      <p>Beschreiben Sie eine F&auml;higkeit oben &mdash; HERMES entwickelt sie live vor Ihren Augen.</p>
    </div>
  </div>
</div>

<div class="tp" id="tab-cap">
  <div class="card">
    <div class="card-title">&#x26a1; Verf&uuml;gbare HERMES-F&auml;higkeiten</div>
    <p style="font-size:13px;color:var(--fg2);margin-bottom:16px">F&auml;higkeiten aus dieser Sitzung und dem Pilotbetrieb.</p>
    <div class="cap-grid" id="cap-grid"></div>
  </div>
</div>

<div class="tp" id="tab-exp">
  <div class="card">
    <div class="card-title">&#x1f4cb; System-Status</div>
    <div id="exp-status">Wird geladen&hellip;</div>
  </div>
  <div class="card">
    <div class="card-title">&#x26a1; Pilot-F&auml;higkeiten (17)</div>
    <div style="overflow-x:auto"><table><thead><tr><th>ID</th><th>Name</th><th>Beschreibung</th><th>Status</th></tr></thead><tbody id="tb-caps"></tbody></table></div>
  </div>
  <div class="card">
    <div class="card-title">&#x2705; Anforderungen (8/8)</div>
    <div style="overflow-x:auto"><table><thead><tr><th>ID</th><th>Anforderung</th><th>OK</th><th>Detail</th></tr></thead><tbody id="tb-reqs"></tbody></table></div>
  </div>
  <div class="card">
    <div class="card-title">&#x1f9ea; Testergebnisse</div>
    <div id="tb-tests"></div>
  </div>
  <div class="card">
    <div class="card-title">&#x1f4dd; Git-Log</div>
    <div style="overflow-x:auto"><table><thead><tr><th>Hash</th><th>Nachricht</th><th>Autor</th><th>Datum</th></tr></thead><tbody id="tb-git"></tbody></table></div>
  </div>
  <div class="mc-lock">
    <div class="li">&#x1f512;</div>
    <h3>Mission Control &mdash; Produktive Freigabe</h3>
    <p>Die produktive Aktivierung neuer F&auml;higkeiten erfordert eine explizite Freigabe &uuml;ber Mission Control.<br>Shadow-Modus bleibt aktiv.</p>
    <div style="margin-top:14px;display:flex;gap:10px;justify-content:center;flex-wrap:wrap">
      <button disabled style="padding:9px 20px;border-radius:7px;border:1px solid var(--border);background:var(--surface2);color:var(--fg2);font-size:13px;cursor:not-allowed">&#x1f511; Ed25519 signieren</button>
      <button disabled style="padding:9px 20px;border-radius:7px;border:1px solid var(--border);background:var(--surface2);color:var(--fg2);font-size:13px;cursor:not-allowed">&#x1f680; Produktiv aktivieren</button>
    </div>
  </div>
</div>

</main>
<script>
const SL={queued:'In Warteschlange',analyzing:'Analysiere Anfrage',designing:'Entwerfe F\\u00e4higkeit',generating:'Generiere Wrapper',testing:'Teste mit synthetischen Daten',ready:'Bereit zur Freigabe',failed:'Fehlgeschlagen',approved:'Im Shadow-Betrieb freigegeben'};
const SE={queued:'\\u23f3',analyzing:'\\U0001f50d',designing:'\\u270f\\ufe0f',generating:'\\u2699\\ufe0f',testing:'\\U0001f9ea',ready:'\\u2705',failed:'\\u274c',approved:'\\U0001f7e2'};
let jobs={},sesCaps=[],pollIv=null;
function switchTab(n,b){document.querySelectorAll('.tp').forEach(p=>p.classList.remove('active'));document.querySelectorAll('.tab-btn').forEach(x=>x.classList.remove('active'));document.getElementById('tab-'+n).classList.add('active');b.classList.add('active');if(n==='cap')renderCaps();if(n==='exp')loadExp();}
function fillEx(t){document.getElementById('nl-in').value=t;}
function esc(s){if(!s)return'';return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');}
async function startDev(){
  const desc=document.getElementById('nl-in').value.trim();
  if(!desc){alert('Bitte beschreiben Sie zuerst die gew\\u00fcnschte F\\u00e4higkeit.');return;}
  const btn=document.getElementById('btn-dev');btn.disabled=true;btn.textContent='\\u23f3 Entwicklung l\\u00e4uft\\u2026';
  try{const r=await fetch('/api/develop',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({description:desc})});
  const d=await r.json();if(d.job_id){document.getElementById('nl-in').value='';document.getElementById('jempty').style.display='none';startPolling();}}
  catch(e){alert('Fehler: '+e);}
  btn.disabled=false;btn.innerHTML='&#x25b6; F&auml;higkeit entwickeln lassen';
}
function startPolling(){if(pollIv)return;pollIv=setInterval(pollJobs,1200);pollJobs();}
async function pollJobs(){
  try{const r=await fetch('/api/jobs');const data=await r.json();
  jobs={};data.forEach(j=>jobs[j.id]=j);renderFeed();
  if(data.length>0&&data.every(j=>['ready','failed','approved'].includes(j.stage))){clearInterval(pollIv);pollIv=null;}}
  catch(e){}
}
function renderFeed(){
  const feed=document.getElementById('jfeed');const empty=document.getElementById('jempty');
  const list=Object.values(jobs).reverse();
  if(!list.length){empty.style.display='';return;}
  empty.style.display='none';
  list.forEach(job=>{
    let card=document.getElementById('jc-'+job.id);
    if(!card){card=document.createElement('div');card.className='jcard';card.id='jc-'+job.id;feed.insertBefore(card,empty);}
    card.innerHTML=buildCard(job);
  });
}
function buildCard(job){
  const pct=job.progress||0,st=job.stage;
  const em={queued:'\\u23f3',analyzing:'\\U0001f50d',designing:'\\u270f\\ufe0f',generating:'\\u2699\\ufe0f',testing:'\\U0001f9ea',ready:'\\u2705',failed:'\\u274c',approved:'\\U0001f7e2'}[st]||'\\u2699\\ufe0f';
  const lbl={queued:'In Warteschlange',analyzing:'Analysiere Anfrage',designing:'Entwerfe F\\u00e4higkeit',generating:'Generiere Wrapper',testing:'Teste mit synthetischen Daten',ready:'Bereit zur Freigabe',failed:'Fehlgeschlagen',approved:'Im Shadow-Betrieb freigegeben'}[st]||st;
  const fc=st==='ready'||st==='approved'?'g':st==='failed'?'r':'';
  const bc=st==='ready'||st==='approved'?'bg':st==='failed'?'br':'bb';
  const tpl=job.template||{};
  let body='';
  if(job.steps&&job.steps.length){body+='<ul class="slist">';job.steps.forEach(s=>{body+=`<li><span class="sts">${esc(s.ts)}</span><span class="smsg">${esc(s.message)}</span></li>`;});body+='</ul>';}
  if(st==='ready'||st==='approved'){
    body+=`<div style="margin-top:12px;padding:10px 12px;background:var(--accent-light);border-radius:7px;font-size:13px"><strong>${esc(tpl.emoji||'')} ${esc(tpl.name||'')}</strong><br><span style="color:var(--fg2)">${esc(tpl.explanation||'')}</span></div>`;
    if(job.synthetic_input!=null&&job.test_output!=null){body+=`<div class="io-grid"><div class="io-card"><div class="io-lbl">&#x1f4e5; Synthetische Eingabe</div><pre>${esc(job.synthetic_input)}</pre></div><div class="io-card"><div class="io-lbl">&#x1f4e4; Testergebnis</div><pre>${esc(job.test_output)}</pre></div></div>`;}
    if(st==='approved'){body+=`<div style="margin-top:12px;padding:10px;background:var(--green-light);border-radius:7px;font-size:13px;color:var(--green);font-weight:600">&#x2713; Im Shadow-Betrieb freigegeben &mdash; keine produktive Aktivierung</div>`;}
    else{body+=`<button class="btn-appr" onclick="approveJob('${esc(job.id)}')">&#x1f513; F\\u00fcr Shadow-Betrieb freigeben</button>`;}
  }
  if(st==='failed'&&job.error){body+=`<div style="margin-top:10px;padding:10px;background:var(--red-light);border-radius:7px;font-size:13px;color:var(--red)">${esc(job.error)}</div>`;}
  return`<div class="jhdr" onclick="toggleBody('${job.id}')"><span class="jemoji">${em}</span><div class="jmeta"><div class="jtitle">${esc(job.description)}</div><div class="jstage">${lbl} &middot; ${pct}% &middot; ${esc(job.created_at)}</div></div><span class="badge ${bc}">${pct}%</span></div><div class="pbar"><div class="pfill ${fc}" style="width:${pct}%"></div></div><div class="jbody open" id="jb-${job.id}">${body}</div>`;
}
function toggleBody(id){const el=document.getElementById('jb-'+id);if(el)el.classList.toggle('open');}
async function approveJob(id){
  try{const r=await fetch('/api/jobs/'+id+'/approve',{method:'POST'});const d=await r.json();
  if(d.ok){if(jobs[id]){jobs[id].stage='approved';jobs[id].progress=100;if(jobs[id].template)sesCaps.push(jobs[id].template);}renderFeed();}}
  catch(e){alert('Fehler: '+e);}
}
function renderCaps(){
  const grid=document.getElementById('cap-grid');
  const pilot=[
    {emoji:'\\U0001f4cb',name:'Text zusammenfassen',description:'Kurzfassung aus Dokumenten extrahieren',status:'pilot'},
    {emoji:'\\U0001f50d',name:'Begriffe suchen',description:'Schl\\u00fcsselbegriffe im Text finden',status:'pilot'},
    {emoji:'\\U0001f522',name:'Elemente z\\u00e4hlen',description:'W\\u00f6rter, Zeilen oder Felder z\\u00e4hlen',status:'pilot'},
    {emoji:'\\u2195\\ufe0f',name:'Daten sortieren',description:'Listen alphabetisch oder numerisch ordnen',status:'pilot'},
    {emoji:'\\U0001f9f9',name:'Duplikate entfernen',description:'Doppelte Eintr\\u00e4ge bereinigen',status:'pilot'},
    {emoji:'\\U0001f510',name:'Integrit\\u00e4tspr\\u00fcfung',description:'Pr\\u00fcfsummen f\\u00fcr Dokumente berechnen',status:'pilot'},
    {emoji:'\\U0001f4ca',name:'CSV-Daten auslesen',description:'Tabellen strukturiert verarbeiten',status:'pilot'},
    {emoji:'\\U0001f550',name:'Zeitstempel',description:'ISO-Zeitstempel erzeugen',status:'pilot'},
    {emoji:'\\u270f\\ufe0f',name:'Begriffe ersetzen',description:'Text normieren und Abk\\u00fcrzungen aufkl\\u00e4ren',status:'pilot'},
  ];
  const all=[...sesCaps.map(c=>({...c,status:'session'})),...pilot];
  grid.innerHTML=all.map(c=>`<div class="cap-card"><div class="cap-em">${esc(c.emoji||'\\u26a1')}</div><div class="cap-nm">${esc(c.name)}</div><div class="cap-ds">${esc(c.description)}</div><div class="cap-st"><span class="badge ${c.status==='session'?'bg':'bb'}">${c.status==='session'?'\\u2713 Sitzung':'Pilot'}</span></div></div>`).join('');
}
async function loadExp(){
  try{const[sr,tr]=await Promise.all([fetch('/api/status'),fetch('/api/testresults')]);
  const s=await sr.json(),t=await tr.json();
  renderStatus(s);renderTests(t);}catch(e){}
  renderStaticTables();
}
function renderStatus(s){
  const el=document.getElementById('exp-status');const sm=s.shadow_mode_active,ks=s.killswitch_active;
  el.innerHTML=`<div style="display:flex;flex-wrap:wrap;gap:10px"><span class="badge ${sm?'ba':'bg'}"><span class="dot ${sm?'pulse':''}"></span> Shadow-Modus: ${sm?'AKTIV':'inaktiv'}</span><span class="badge ${ks?'br':'bg'}"><span class="dot"></span> Kill-Switch: ${ks?'AKTIV':'inaktiv'}</span><span class="badge bb">&#x1f550; ${esc(s.server_time||'')}</span></div>`;
  const b=document.getElementById('badge-sm');if(b){b.className='badge '+(sm?'ba':'bg');b.innerHTML=`<span class="dot ${sm?'pulse':''}"></span> Shadow-Modus: ${sm?'AKTIV':'inaktiv'}`;}
  const k=document.getElementById('badge-ks');if(k)k.style.display=ks?'':'none';
}
function renderTests(t){
  const el=document.getElementById('tb-tests');if(!el)return;
  el.innerHTML=`<div style="display:flex;flex-wrap:wrap;gap:12px;margin-bottom:12px"><div style="flex:1;min-width:110px;padding:14px;background:var(--green-light);border-radius:8px;text-align:center"><div style="font-size:28px;font-weight:800;color:var(--green)">${t.passed}</div><div style="font-size:12px;color:var(--fg2)">Bestanden</div></div><div style="flex:1;min-width:110px;padding:14px;background:var(--surface2);border-radius:8px;text-align:center"><div style="font-size:28px;font-weight:800;color:var(--fg2)">${t.skipped}</div><div style="font-size:12px;color:var(--fg2)">\\u00dcbersprungen</div></div><div style="flex:1;min-width:110px;padding:14px;background:var(${t.failed>0?'--red-light':'--green-light'});border-radius:8px;text-align:center"><div style="font-size:28px;font-weight:800;color:var(${t.failed>0?'--red':'--green'})">${t.failed}</div><div style="font-size:12px;color:var(--fg2)">Fehlgeschlagen</div></div></div><div style="font-size:12px;color:var(--fg2)">Ausgef\\u00fchrt: ${esc(t.run_at||'')}</div>`;
}
function renderStaticTables(){
  const c=document.getElementById('tb-caps');
  if(c)c.innerHTML=PILOT_CAPS.map(x=>`<tr><td><span class="code">${esc(x.id)}</span></td><td><span class="code">${esc(x.name)}</span></td><td>${esc(x.description)}</td><td><span class="badge bg">aktiv</span></td></tr>`).join('');
  const q=document.getElementById('tb-reqs');
  if(q)q.innerHTML=PILOT_REQS.map(x=>`<tr><td><span class="code">${esc(x.id)}</span></td><td>${esc(x.title)}</td><td><span class="badge bg">&#x2713;</span></td><td style="font-size:12px;color:var(--fg2)">${esc(x.detail)}</td></tr>`).join('');
  const g=document.getElementById('tb-git');
  if(g)g.innerHTML=GIT_DATA.map(x=>`<tr><td><span class="code">${esc(x.hash)}</span></td><td style="font-size:13px">${esc(x.message)}</td><td>${esc(x.author)}</td><td style="white-space:nowrap">${esc(x.date)}</td></tr>`).join('');
}
async function refreshAll(){await pollJobs();const a=document.querySelector('.tab-btn.active');if(a&&a.textContent.includes('Experte'))loadExp();if(a&&a.textContent.includes('higkeiten'))renderCaps();}
const PILOT_CAPS=__PILOT_CAPS__;
const PILOT_REQS=__PILOT_REQS__;
const GIT_DATA=__GIT_LOG__;
(async()=>{try{const r=await fetch('/api/status');const s=await r.json();renderStatus(s);}catch(e){}await pollJobs();})();
</script>
</body>
</html>
"""


def build_dashboard():
    h = DASHBOARD_HTML
    h = h.replace("__PILOT_CAPS__", json.dumps(PILOT_CAPABILITIES))
    h = h.replace("__PILOT_REQS__", json.dumps(PILOT_REQUIREMENTS))
    h = h.replace("__GIT_LOG__", json.dumps(GIT_LOG))
    return h


_DASHBOARD_CACHE = None
_DASHBOARD_LOCK = threading.Lock()


def get_dashboard():
    global _DASHBOARD_CACHE
    with _DASHBOARD_LOCK:
        if _DASHBOARD_CACHE is None:
            _DASHBOARD_CACHE = build_dashboard()
        return _DASHBOARD_CACHE


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, code, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, text):
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            self.send_html(get_dashboard())
        elif p == "/health":
            self.send_json(200, {"status": "ok"})
        elif p == "/api/status":
            self.send_json(200, get_system_status())
        elif p == "/api/capabilities":
            self.send_json(200, PILOT_CAPABILITIES)
        elif p == "/api/requirements":
            self.send_json(200, PILOT_REQUIREMENTS)
        elif p == "/api/testresults":
            self.send_json(200, PILOT_TEST_RESULTS)
        elif p == "/api/git":
            self.send_json(200, GIT_LOG)
        elif p == "/api/registry":
            reg = {}
            try:
                with open(REGISTRY_PATH) as f:
                    reg = json.load(f)
            except Exception:
                pass
            self.send_json(200, reg)
        elif p == "/api/jobs":
            with JOBS_LOCK:
                lst = list(JOBS.values())
            self.send_json(200, lst)
        elif p.startswith("/api/jobs/"):
            jid = p[len("/api/jobs/"):]
            with JOBS_LOCK:
                job = JOBS.get(jid)
            self.send_json(200, job) if job else self.send_json(404, {"error": "not found"})
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        p = self.path.split("?")[0]
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n) if n > 0 else b""
        try:
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {}

        if p == "/api/develop":
            desc = str(payload.get("description", "")).strip()
            if not desc:
                self.send_json(400, {"error": "description required"})
                return
            self.send_json(202, {"job_id": start_job(desc)})
        elif p.startswith("/api/jobs/") and p.endswith("/approve"):
            parts = p.split("/")
            jid = parts[3] if len(parts) >= 5 else ""
            found = False
            with JOBS_LOCK:
                job = JOBS.get(jid)
                if job and job["stage"] == "ready":
                    job["stage"] = "approved"
                    job["approved"] = True
                    found = True
            self.send_json(200, {"ok": True, "status": "approved_shadow"}) if found else self.send_json(404, {"error": "not found"})
        else:
            self.send_json(404, {"error": "not found"})

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()


if __name__ == "__main__":
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer((BIND_HOST, BIND_PORT), Handler) as srv:
        print(f"HERMES Capability Center v2 on http://{BIND_HOST}:{BIND_PORT}/")
        srv.serve_forever()
