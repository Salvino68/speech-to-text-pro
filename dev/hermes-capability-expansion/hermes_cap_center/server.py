#!/usr/bin/env python3
"""
HERMES Capability Center — DEV Dashboard Server
Binds to Tailscale interface (100.108.47.99:9090) by default.

Usage:
    python3 server.py [host] [port]

Default: host=100.108.47.99  port=9090
"""

import json
import os
import sys
import subprocess
import http.server
import socketserver
import pathlib
from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qs

BIND_HOST = sys.argv[1] if len(sys.argv) > 1 else "100.108.47.99"
BIND_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 9090

HERE = pathlib.Path(__file__).parent
REGISTRY_PATH = "/home/andreas/AI_Pipeline/DEV/HERMES_ACTIVE_CAPABILITY_REGISTRY.json"
KILLSWITCH_FILE = "/tmp/HERMES_CAPABILITY_KILLSWITCH"
TEST_RESULTS_PATH = HERE.parent / "test_results.json"

PILOT_CAPABILITIES = [
    {"id": "text.word_count",     "version": "0.1.0", "tool": "wc",      "name": "Wörter zählen",          "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "text.base64_encode",  "version": "0.1.0", "tool": "base64",  "name": "Base64 kodieren",         "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "text.base64_decode",  "version": "0.1.0", "tool": "base64",  "name": "Base64 dekodieren",       "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "text.sort_lines",     "version": "0.1.0", "tool": "sort",    "name": "Zeilen sortieren",        "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "text.unique_lines",   "version": "0.1.0", "tool": "uniq",    "name": "Duplikate entfernen",     "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "text.cut_fields",     "version": "0.1.0", "tool": "cut",     "name": "Felder ausschneiden",     "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "text.transliterate",  "version": "0.1.0", "tool": "tr",      "name": "Zeichen ersetzen",        "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "text.head_lines",     "version": "0.1.0", "tool": "head",    "name": "Erste Zeilen ausgeben",   "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "text.tail_lines",     "version": "0.1.0", "tool": "tail",    "name": "Letzte Zeilen ausgeben",  "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "file.identify_type",  "version": "0.1.0", "tool": "file",    "name": "Dateityp erkennen",       "group": "file",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "file.stat_info",      "version": "0.1.0", "tool": "stat",    "name": "Dateiinformationen",      "group": "file",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "binary.hex_dump",     "version": "0.1.0", "tool": "xxd",     "name": "Hex-Dump",               "group": "binary", "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "binary.octal_dump",   "version": "0.1.0", "tool": "od",      "name": "Oktal-Dump",             "group": "binary", "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "binary.string_extract","version": "0.1.0", "tool": "strings", "name": "Zeichenketten extrahieren","group": "binary", "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "text.number_lines",   "version": "0.1.0", "tool": "nl",      "name": "Zeilen nummerieren",      "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "text.fold_lines",     "version": "0.1.0", "tool": "fold",    "name": "Zeilen umbrechen",        "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
    {"id": "text.format_text",    "version": "0.1.0", "tool": "fmt",     "name": "Text formatieren",        "group": "text",   "privilege_level": "none", "schema_source": "DynamicCapabilitySpec", "human_coding_required": False},
]

PILOT_REQUIREMENTS = [
    {"id": "P-01", "title": "Kill-Switch Reset (Broken Symlink)", "status": "erfüllt", "detail": "os.path.lexists() — erkennt kaputte Symlinks zuverlässig"},
    {"id": "P-02", "title": "Shadow-Modus-Integration", "status": "erfüllt", "detail": "can_execute() prüft Shadow nach Kill-Switch; Kill-Switch hat Vorrang"},
    {"id": "P-03", "title": "DynamicCapabilityGenerator — 17 Specs", "status": "erfüllt", "detail": "17 DynamicCapabilitySpec-Instanzen; alle ast.parse()-validiert"},
    {"id": "P-04", "title": "Schema-Validierung ohne Ausnahmen", "status": "erfüllt", "detail": "schema_source='DynamicCapabilitySpec'; human_coding_required=False"},
    {"id": "P-05", "title": "JARVIS-Unabhängigkeit", "status": "erfüllt", "detail": "10.000 Prüfungen < 500ms; keine JARVIS-Importe; keine Hintergrundthreads"},
    {"id": "P-06", "title": "Vollständige Testsuite-Kompatibilität", "status": "erfüllt", "detail": "381 bestanden, 8 übersprungen, 0 fehlgeschlagen (ohne HERMES_SHADOW_MODE)"},
    {"id": "P-07", "title": "Audit-Kette & Integritätsprüfung", "status": "erfüllt", "detail": "verify_chain() → (bool, int|None); lückenlose Hash-Kette"},
    {"id": "P-08", "title": "Rückzugsplan (Sentinel & Env-Var)", "status": "erfüllt", "detail": "HERMES_CAPABILITY_KILLSWITCH=1 oder Sentineldatei deaktiviert sofort"},
]

PILOT_TEST_RESULTS = {
    "pilot_suite":  {"passed": 109, "skipped": 2, "failed": 0, "mode": "HERMES_SHADOW_MODE=1"},
    "full_suite":   {"passed": 381, "skipped": 8, "failed": 0, "mode": "normal"},
    "last_run":     "2026-12-07",
    "commit":       "e783708",
    "branch":       "claude/remote-control-g356qt",
}

GIT_LOG = [
    {"sha": "e783708", "msg": "fix(hermes-cap): fix verify_chain() tuple return type in audit tests"},
    {"sha": "b2cc634", "msg": "fix(hermes-cap): fix pilot test suite — correct exception types, AuditLog API, forbidden terms"},
    {"sha": "2b56005", "msg": "feat(hermes-cap): pilot phase — shadow mode, symlink fix, dynamic generator, 20-req test suite"},
    {"sha": "9e1a1b9", "msg": "fix(hermes): use registry.store.CapabilityStore in killswitch test"},
    {"sha": "34cf718", "msg": "hermes: 7-Punkte-Abnahme — LOW-01/02, sha256sum, kill switch"},
]


def get_system_status():
    ks_env = os.environ.get("HERMES_CAPABILITY_KILLSWITCH", "")
    ks_file = os.path.lexists(KILLSWITCH_FILE)
    ks_active = ks_env.lower() in ("1", "true") or ks_file
    ks_reason = None
    if ks_env.lower() in ("1", "true"):
        ks_reason = f"Umgebungsvariable HERMES_CAPABILITY_KILLSWITCH={ks_env}"
    elif ks_file:
        ks_reason = f"Sentinel-Datei vorhanden: {KILLSWITCH_FILE}"

    sm_env = os.environ.get("HERMES_SHADOW_MODE", "")
    sm_active = sm_env.lower() in ("1", "true")

    hermes_registry = None
    if os.path.exists(REGISTRY_PATH):
        try:
            with open(REGISTRY_PATH) as f:
                reg = json.load(f)
            hermes_registry = {
                "generated_at": reg.get("generated_at"),
                "hermes_status": reg.get("hermes_state", {}).get("status"),
                "channels_active": sum(1 for v in reg.get("channels", {}).values()
                                       if isinstance(v, dict) and "production_active" in v.get("status", "")),
            }
        except Exception:
            hermes_registry = {"error": "Datei nicht lesbar"}

    return {
        "killswitch_active": ks_active,
        "killswitch_reason": ks_reason,
        "shadow_mode_active": sm_active,
        "shadow_mode_reason": f"HERMES_SHADOW_MODE={sm_env}" if sm_active else None,
        "capability_expansion_enabled": not ks_active,
        "hermes_registry": hermes_registry,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "server_pid": os.getpid(),
    }


def get_live_git_log():
    repo = HERE.parent.parent.parent
    try:
        result = subprocess.run(
            ["git", "log", "--oneline", "-10", "--", "dev/hermes-capability-expansion/"],
            capture_output=True, text=True, cwd=str(repo), timeout=5
        )
        if result.returncode == 0:
            entries = []
            for line in result.stdout.strip().splitlines():
                sha, _, msg = line.partition(" ")
                entries.append({"sha": sha, "msg": msg})
            return entries
    except Exception:
        pass
    return GIT_LOG


DASHBOARD_HTML = r"""<!doctype html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HERMES Capability Center</title>
<style>
:root {
  --bg: #f0f2f5; --surface: #ffffff; --surface2: #f8f9fb;
  --border: #e1e4e8; --text: #1a1d23; --text2: #6b7280;
  --accent: #2563eb; --accent2: #1d4ed8;
  --green: #16a34a; --green-bg: #dcfce7;
  --yellow: #d97706; --yellow-bg: #fef9c3;
  --red: #dc2626; --red-bg: #fee2e2;
  --blue-bg: #dbeafe; --blue: #1d4ed8;
  --shadow: 0 1px 3px rgba(0,0,0,.08), 0 1px 2px rgba(0,0,0,.04);
  --shadow-lg: 0 4px 16px rgba(0,0,0,.10);
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    --bg: #0f1117; --surface: #1a1d2e; --surface2: #252838;
    --border: #2d3148; --text: #e2e8f0; --text2: #94a3b8;
    --accent: #3b82f6; --accent2: #60a5fa;
    --green-bg: #052e16; --yellow-bg: #422006; --red-bg: #450a0a; --blue-bg: #172554;
    color-scheme: dark;
  }
}
:root[data-theme="dark"] {
  --bg: #0f1117; --surface: #1a1d2e; --surface2: #252838;
  --border: #2d3148; --text: #e2e8f0; --text2: #94a3b8;
  --accent: #3b82f6; --accent2: #60a5fa;
  --green-bg: #052e16; --yellow-bg: #422006; --red-bg: #450a0a; --blue-bg: #172554;
  color-scheme: dark;
}
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,sans-serif;font-size:14px;line-height:1.5}
a{color:var(--accent);text-decoration:none}
.app{max-width:1400px;margin:0 auto;padding:0 16px 48px}

/* Header */
.header{position:sticky;top:0;z-index:100;background:var(--surface);border-bottom:1px solid var(--border);padding:12px 20px;display:flex;align-items:center;gap:16px;box-shadow:var(--shadow)}
.header-logo{font-size:18px;font-weight:700;letter-spacing:-.3px;color:var(--text)}
.header-logo span{color:var(--accent)}
.header-badges{display:flex;gap:8px;flex-wrap:wrap;margin-left:auto;align-items:center}
.badge{display:inline-flex;align-items:center;gap:5px;padding:3px 10px;border-radius:99px;font-size:12px;font-weight:600;white-space:nowrap}
.badge-green{background:var(--green-bg);color:var(--green)}
.badge-yellow{background:var(--yellow-bg);color:var(--yellow)}
.badge-red{background:var(--red-bg);color:var(--red)}
.badge-blue{background:var(--blue-bg);color:var(--blue)}
.badge-dot{width:7px;height:7px;border-radius:50%;background:currentColor;flex-shrink:0}
.header-refresh{background:none;border:1px solid var(--border);color:var(--text2);border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer}
.header-refresh:hover{background:var(--surface2)}
.theme-btn{background:none;border:1px solid var(--border);color:var(--text2);border-radius:6px;padding:4px 8px;font-size:12px;cursor:pointer}

/* Stats row */
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin:20px 0 24px}
.stat{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:16px;text-align:center;box-shadow:var(--shadow)}
.stat-value{font-size:28px;font-weight:700;line-height:1}
.stat-label{font-size:12px;color:var(--text2);margin-top:4px}
.stat.green .stat-value{color:var(--green)}
.stat.blue .stat-value{color:var(--accent)}
.stat.yellow .stat-value{color:var(--yellow)}
.stat.red .stat-value{color:var(--red)}

/* Sections */
.section{margin-bottom:28px}
.section-title{font-size:13px;font-weight:700;text-transform:uppercase;letter-spacing:.6px;color:var(--text2);margin-bottom:12px;display:flex;align-items:center;gap:8px}
.section-title::after{content:'';flex:1;height:1px;background:var(--border)}

/* Capability grid */
.cap-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:10px}
.cap-card{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:12px 14px;cursor:pointer;transition:box-shadow .15s,border-color .15s}
.cap-card:hover{box-shadow:var(--shadow-lg);border-color:var(--accent)}
.cap-card.active-card{border-color:var(--accent);box-shadow:0 0 0 2px color-mix(in srgb,var(--accent) 20%,transparent)}
.cap-header{display:flex;align-items:flex-start;gap:8px}
.cap-icon{width:28px;height:28px;border-radius:6px;display:grid;place-items:center;font-size:14px;flex-shrink:0}
.cap-icon.text{background:var(--blue-bg);color:var(--blue)}
.cap-icon.file{background:var(--green-bg);color:var(--green)}
.cap-icon.binary{background:var(--yellow-bg);color:var(--yellow)}
.cap-name{font-weight:600;font-size:13px;line-height:1.3}
.cap-id{font-family:monospace;font-size:11px;color:var(--text2);margin-top:3px}
.cap-tool{display:inline-block;background:var(--surface2);border:1px solid var(--border);border-radius:4px;padding:1px 6px;font-family:monospace;font-size:11px;margin-top:6px}
.cap-status{display:flex;gap:6px;margin-top:8px;flex-wrap:wrap}
.cap-badge{font-size:10px;padding:1px 7px;border-radius:99px;font-weight:600}
.cap-badge.shadow{background:var(--blue-bg);color:var(--blue)}
.cap-badge.dynamic{background:var(--green-bg);color:var(--green)}

/* Detail panel */
.detail-panel{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:20px;margin-top:12px;display:none}
.detail-panel.open{display:block}
.detail-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(200px,1fr));gap:12px;margin-top:12px}
.detail-field{font-size:12px}
.detail-field dt{color:var(--text2);font-weight:600;margin-bottom:2px}
.detail-field dd{font-family:monospace;font-size:12px}

/* Pipeline */
.pipeline{display:flex;align-items:center;gap:0;overflow-x:auto;padding:4px 0}
.pipe-step{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:12px 16px;text-align:center;min-width:140px;flex-shrink:0}
.pipe-step.done{border-color:var(--green);background:var(--green-bg)}
.pipe-step.pending{border-color:var(--yellow);background:var(--yellow-bg)}
.pipe-step.locked{border-color:var(--border);opacity:.6}
.pipe-step-name{font-size:12px;font-weight:700}
.pipe-step-sub{font-size:11px;color:var(--text2);margin-top:3px}
.pipe-step.done .pipe-step-sub{color:var(--green)}
.pipe-step.pending .pipe-step-sub{color:var(--yellow)}
.pipe-arrow{font-size:18px;color:var(--text2);flex-shrink:0;padding:0 4px}

/* Requirements */
.req-list{display:grid;gap:8px}
.req-item{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:12px 14px;display:flex;gap:12px;align-items:flex-start}
.req-check{width:20px;height:20px;border-radius:50%;background:var(--green-bg);color:var(--green);display:grid;place-items:center;font-size:12px;flex-shrink:0;font-weight:700;margin-top:1px}
.req-id{font-family:monospace;font-size:11px;color:var(--text2);font-weight:700;flex-shrink:0;margin-top:1px;min-width:36px}
.req-title{font-weight:600;font-size:13px}
.req-detail{font-size:12px;color:var(--text2);margin-top:3px}

/* Test results */
.test-row{display:flex;gap:16px;flex-wrap:wrap;margin-bottom:12px}
.test-card{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:12px 18px;text-align:center}
.test-card-label{font-size:11px;color:var(--text2);font-weight:600;text-transform:uppercase;letter-spacing:.5px}
.test-card-value{font-size:22px;font-weight:700;margin-top:4px}
.test-card.p .test-card-value{color:var(--green)}
.test-card.s .test-card-value{color:var(--yellow)}
.test-card.f .test-card-value{color:var(--red)}

/* Git log */
.git-entry{display:flex;gap:10px;padding:8px 0;border-bottom:1px solid var(--border);font-size:12px}
.git-entry:last-child{border-bottom:none}
.git-sha{font-family:monospace;color:var(--accent);flex-shrink:0;font-size:11px;padding-top:1px}
.git-msg{color:var(--text)}

/* MC Panel */
.mc-panel{background:var(--surface);border:2px solid var(--border);border-radius:10px;padding:20px;position:relative}
.mc-lock{position:absolute;top:12px;right:12px;background:var(--surface2);border:1px solid var(--border);border-radius:6px;padding:4px 10px;font-size:11px;color:var(--text2);font-weight:600}
.mc-btn{background:var(--surface2);border:1px solid var(--border);border-radius:6px;padding:8px 16px;font-size:13px;font-weight:600;cursor:not-allowed;opacity:.6;color:var(--text2)}

/* KS Panel */
.ks-panel{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:16px;display:flex;align-items:center;gap:16px;flex-wrap:wrap}
.ks-label{font-weight:700;font-size:13px}
.ks-value{font-family:monospace;font-size:12px;padding:4px 10px;border-radius:6px}
.ks-off{background:var(--green-bg);color:var(--green)}
.ks-on{background:var(--red-bg);color:var(--red)}
.ks-reason{font-size:12px;color:var(--text2)}

/* Footer */
.footer{text-align:center;font-size:11px;color:var(--text2);margin-top:32px;padding-top:16px;border-top:1px solid var(--border)}

/* Spinner */
.spinner{display:inline-block;width:14px;height:14px;border:2px solid var(--border);border-top-color:var(--accent);border-radius:50%;animation:spin .7s linear infinite;vertical-align:middle;margin-right:4px}
@keyframes spin{to{transform:rotate(360deg)}}
.loading{opacity:.5;pointer-events:none}
</style>
</head>
<body>
<div class="app">

<div class="header">
  <div class="header-logo">HERMES <span>Capability Center</span></div>
  <div class="header-badges">
    <span class="badge" id="badge-shadow">...</span>
    <span class="badge" id="badge-ks">...</span>
    <span class="badge" id="badge-ts">...</span>
  </div>
  <button class="theme-btn" onclick="toggleTheme()" title="Thema wechseln">◑</button>
  <button class="header-refresh" id="refresh-btn" onclick="refreshAll()">↻ Aktualisieren</button>
</div>

<div class="stats" id="stats-row">
  <div class="stat blue"><div class="stat-value">17</div><div class="stat-label">Fähigkeiten (Pilot)</div></div>
  <div class="stat green"><div class="stat-value" id="stat-passed">109</div><div class="stat-label">Tests bestanden</div></div>
  <div class="stat yellow"><div class="stat-value" id="stat-skipped">2</div><div class="stat-label">Übersprungen</div></div>
  <div class="stat red"><div class="stat-value" id="stat-failed">0</div><div class="stat-label">Fehlgeschlagen</div></div>
  <div class="stat blue"><div class="stat-value">8</div><div class="stat-label">Anforderungen erfüllt</div></div>
  <div class="stat green"><div class="stat-value">0</div><div class="stat-label">Produktiv-Freigaben</div></div>
</div>

<div class="section">
  <div class="section-title">System-Status</div>
  <div class="ks-panel" id="ks-panel">
    <div>
      <div class="ks-label">Kill-Switch</div>
      <div id="ks-value" class="ks-value ks-off">INAKTIV</div>
    </div>
    <div>
      <div class="ks-label">Shadow-Modus</div>
      <div id="sm-value" class="ks-value ks-off">–</div>
    </div>
    <div>
      <div class="ks-label">Capability Expansion</div>
      <div id="ce-value" class="ks-value ks-off">DEV / Shadow</div>
    </div>
    <div style="margin-left:auto">
      <div class="ks-label" style="font-size:11px;font-weight:400;color:var(--text2)" id="ks-reason">Lade…</div>
    </div>
  </div>
</div>

<div class="section">
  <div class="section-title">Entwicklungspipeline</div>
  <div class="pipeline">
    <div class="pipe-step done"><div class="pipe-step-name">Anforderung</div><div class="pipe-step-sub">8 / 8 erfüllt ✓</div></div>
    <div class="pipe-arrow">→</div>
    <div class="pipe-step done"><div class="pipe-step-name">Implementierung</div><div class="pipe-step-sub">17 Fähigkeiten ✓</div></div>
    <div class="pipe-arrow">→</div>
    <div class="pipe-step done"><div class="pipe-step-name">Pilot-Tests</div><div class="pipe-step-sub">109 / 109 ✓</div></div>
    <div class="pipe-arrow">→</div>
    <div class="pipe-step done"><div class="pipe-step-name">Codex-Prüfung</div><div class="pipe-step-sub">e783708 ✓</div></div>
    <div class="pipe-arrow">→</div>
    <div class="pipe-step done"><div class="pipe-step-name">Pilot-Freigabe</div><div class="pipe-step-sub">DEV genehmigt ✓</div></div>
    <div class="pipe-arrow">→</div>
    <div class="pipe-step pending"><div class="pipe-step-name">MC-Freigabe</div><div class="pipe-step-sub">Ausstehend ⟳</div></div>
    <div class="pipe-arrow">→</div>
    <div class="pipe-step locked"><div class="pipe-step-name">Produktiv</div><div class="pipe-step-sub">Gesperrt 🔒</div></div>
  </div>
</div>

<div class="section">
  <div class="section-title">17 Dynamische Fähigkeiten (Pilot)</div>
  <div class="cap-grid" id="cap-grid"></div>
  <div class="detail-panel" id="cap-detail"></div>
</div>

<div class="section">
  <div class="section-title">Pilot-Anforderungen</div>
  <div class="req-list" id="req-list"></div>
</div>

<div class="section">
  <div class="section-title">Testergebnisse</div>
  <div class="test-row">
    <div>
      <div style="font-size:12px;font-weight:700;color:var(--text2);margin-bottom:8px">PILOT-SUITE (HERMES_SHADOW_MODE=1)</div>
      <div style="display:flex;gap:8px">
        <div class="test-card p"><div class="test-card-label">Bestanden</div><div class="test-card-value" id="p1">109</div></div>
        <div class="test-card s"><div class="test-card-label">Übersprungen</div><div class="test-card-value" id="s1">2</div></div>
        <div class="test-card f"><div class="test-card-label">Fehlgeschlagen</div><div class="test-card-value" id="f1">0</div></div>
      </div>
    </div>
    <div>
      <div style="font-size:12px;font-weight:700;color:var(--text2);margin-bottom:8px">VOLLSTÄNDIGE SUITE</div>
      <div style="display:flex;gap:8px">
        <div class="test-card p"><div class="test-card-label">Bestanden</div><div class="test-card-value" id="p2">381</div></div>
        <div class="test-card s"><div class="test-card-label">Übersprungen</div><div class="test-card-value" id="s2">8</div></div>
        <div class="test-card f"><div class="test-card-label">Fehlgeschlagen</div><div class="test-card-value" id="f2">0</div></div>
      </div>
    </div>
  </div>
  <div style="font-size:12px;color:var(--text2);margin-top:8px">Branch: <code>claude/remote-control-g356qt</code> · Commit: <code id="commit-sha">e783708</code> · Stand: <span id="last-run">2026-12-07</span></div>
</div>

<div class="section">
  <div class="section-title">Entwicklungshistorie (Git)</div>
  <div id="git-log" style="background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:12px 16px"></div>
</div>

<div class="section">
  <div class="section-title">MC-Freigabe (Produktivbetrieb)</div>
  <div class="mc-panel">
    <div class="mc-lock">🔒 Gesperrt — ausdrückliche Freigabe erforderlich</div>
    <div style="font-size:13px;font-weight:600;margin-bottom:12px;padding-right:140px">Alle Schreiboperationen erfordern ausdrückliche Mission-Control-Genehmigung.</div>
    <div style="display:flex;gap:8px;flex-wrap:wrap">
      <button class="mc-btn" disabled title="Gesperrt bis MC-Freigabe">Fähigkeit genehmigen</button>
      <button class="mc-btn" disabled title="Gesperrt bis MC-Freigabe">Fähigkeit ablehnen</button>
      <button class="mc-btn" disabled title="Gesperrt bis MC-Freigabe">Kill-Switch aktivieren</button>
      <button class="mc-btn" disabled title="Gesperrt bis MC-Freigabe">Rollback auslösen</button>
    </div>
    <div style="margin-top:12px;font-size:11px;color:var(--text2)">
      Shadow-Modus aktiv → <code>can_execute()</code> gibt stets <code>False</code> zurück · Keine Produktivausführung möglich
    </div>
  </div>
</div>

<div class="footer">
  HERMES Capability Center · DEV · Shadow-Modus · <span id="footer-ts"></span>
  · <a href="/api/status" target="_blank">/api/status</a>
  · <a href="/api/capabilities" target="_blank">/api/capabilities</a>
</div>

</div><!-- .app -->

<script>
const CAPS = [
  {id:"text.word_count",tool:"wc",name:"Wörter zählen",group:"text"},
  {id:"text.base64_encode",tool:"base64",name:"Base64 kodieren",group:"text"},
  {id:"text.base64_decode",tool:"base64",name:"Base64 dekodieren",group:"text"},
  {id:"text.sort_lines",tool:"sort",name:"Zeilen sortieren",group:"text"},
  {id:"text.unique_lines",tool:"uniq",name:"Duplikate entfernen",group:"text"},
  {id:"text.cut_fields",tool:"cut",name:"Felder ausschneiden",group:"text"},
  {id:"text.transliterate",tool:"tr",name:"Zeichen ersetzen",group:"text"},
  {id:"text.head_lines",tool:"head",name:"Erste Zeilen ausgeben",group:"text"},
  {id:"text.tail_lines",tool:"tail",name:"Letzte Zeilen ausgeben",group:"text"},
  {id:"file.identify_type",tool:"file",name:"Dateityp erkennen",group:"file"},
  {id:"file.stat_info",tool:"stat",name:"Dateiinformationen",group:"file"},
  {id:"binary.hex_dump",tool:"xxd",name:"Hex-Dump",group:"binary"},
  {id:"binary.octal_dump",tool:"od",name:"Oktal-Dump",group:"binary"},
  {id:"binary.string_extract",tool:"strings",name:"Zeichenketten extrahieren",group:"binary"},
  {id:"text.number_lines",tool:"nl",name:"Zeilen nummerieren",group:"text"},
  {id:"text.fold_lines",tool:"fold",name:"Zeilen umbrechen",group:"text"},
  {id:"text.format_text",tool:"fmt",name:"Text formatieren",group:"text"},
];
const REQS = [
  {id:"P-01",title:"Kill-Switch Reset (Broken Symlink)",detail:"os.path.lexists() — erkennt kaputte Symlinks zuverlässig"},
  {id:"P-02",title:"Shadow-Modus-Integration",detail:"can_execute() prüft Shadow nach Kill-Switch; Kill-Switch hat Vorrang"},
  {id:"P-03",title:"DynamicCapabilityGenerator — 17 Specs",detail:"17 DynamicCapabilitySpec-Instanzen; alle ast.parse()-validiert"},
  {id:"P-04",title:"Schema-Validierung ohne Ausnahmen",detail:"schema_source='DynamicCapabilitySpec'; human_coding_required=False"},
  {id:"P-05",title:"JARVIS-Unabhängigkeit",detail:"10.000 Prüfungen < 500ms; keine JARVIS-Importe; keine Hintergrundthreads"},
  {id:"P-06",title:"Vollständige Testsuite-Kompatibilität",detail:"381 bestanden, 8 übersprungen, 0 fehlgeschlagen (ohne HERMES_SHADOW_MODE)"},
  {id:"P-07",title:"Audit-Kette & Integritätsprüfung",detail:"verify_chain() → (bool, int|None); lückenlose Hash-Kette"},
  {id:"P-08",title:"Rückzugsplan (Sentinel & Env-Var)",detail:"HERMES_CAPABILITY_KILLSWITCH=1 oder Sentineldatei deaktiviert sofort"},
];
const ICON = {text:"T",file:"F",binary:"B"};
const ICON_EMOJI = {text:"📝",file:"📄",binary:"🔢"};

let activeCard = null;

function renderCaps() {
  const grid = document.getElementById('cap-grid');
  grid.innerHTML = CAPS.map((c,i) => `
    <div class="cap-card" id="cap-${i}" onclick="toggleDetail(${i})">
      <div class="cap-header">
        <div class="cap-icon ${c.group}">${ICON_EMOJI[c.group]}</div>
        <div>
          <div class="cap-name">${c.name}</div>
          <div class="cap-id">${c.id}</div>
        </div>
      </div>
      <span class="cap-tool">${c.tool}</span>
      <div class="cap-status">
        <span class="cap-badge shadow">Shadow</span>
        <span class="cap-badge dynamic">DynGen</span>
      </div>
    </div>
  `).join('');
}

function toggleDetail(i) {
  const c = CAPS[i];
  const panel = document.getElementById('cap-detail');
  const card = document.getElementById('cap-'+i);
  if (activeCard === i) {
    panel.classList.remove('open');
    card.classList.remove('active-card');
    activeCard = null;
    return;
  }
  if (activeCard !== null) document.getElementById('cap-'+activeCard)?.classList.remove('active-card');
  activeCard = i;
  card.classList.add('active-card');
  panel.classList.add('open');
  panel.innerHTML = `
    <div style="font-size:14px;font-weight:700;margin-bottom:12px">
      ${ICON_EMOJI[c.group]} ${c.name} <code style="font-size:12px;font-weight:400;margin-left:8px">${c.id}</code>
    </div>
    <div class="detail-grid">
      <dl class="detail-field"><dt>Tool</dt><dd>${c.tool}</dd></dl>
      <dl class="detail-field"><dt>Version</dt><dd>0.1.0</dd></dl>
      <dl class="detail-field"><dt>Gruppe</dt><dd>${c.group}</dd></dl>
      <dl class="detail-field"><dt>Schema-Quelle</dt><dd>DynamicCapabilitySpec</dd></dl>
      <dl class="detail-field"><dt>Human-Coding nötig</dt><dd>Nein</dd></dl>
      <dl class="detail-field"><dt>Privileg-Level</dt><dd>none</dd></dl>
      <dl class="detail-field"><dt>Shadow-Modus</dt><dd>Aktiv (can_execute()→False)</dd></dl>
      <dl class="detail-field"><dt>Produktiv-Freigabe</dt><dd>Ausstehend 🔒</dd></dl>
    </div>
    <div style="margin-top:12px;font-size:12px;color:var(--text2)">
      Demo (synthetische Daten) nicht verfügbar im Shadow-Modus.
      Kill-Switch inaktiv · Produktivausführung gesperrt.
    </div>
  `;
  panel.scrollIntoView({behavior:'smooth',block:'nearest'});
}

function renderReqs() {
  document.getElementById('req-list').innerHTML = REQS.map(r => `
    <div class="req-item">
      <div class="req-check">✓</div>
      <div class="req-id">${r.id}</div>
      <div>
        <div class="req-title">${r.title}</div>
        <div class="req-detail">${r.detail}</div>
      </div>
    </div>
  `).join('');
}

function renderGitLog(entries) {
  document.getElementById('git-log').innerHTML = entries.map(e => `
    <div class="git-entry">
      <span class="git-sha">${e.sha}</span>
      <span class="git-msg">${e.msg}</span>
    </div>
  `).join('');
}

async function loadStatus() {
  try {
    const r = await fetch('/api/status');
    const d = await r.json();
    const now = new Date(d.timestamp);
    document.getElementById('footer-ts').textContent = now.toLocaleString('de-AT');
    document.getElementById('badge-ts').textContent = now.toLocaleTimeString('de-AT');
    document.getElementById('badge-ts').className = 'badge badge-blue';

    // Kill switch
    const ks = d.killswitch_active;
    document.getElementById('badge-ks').textContent = ks ? '🔴 Kill-Switch AKTIV' : '🟢 Kill-Switch inaktiv';
    document.getElementById('badge-ks').className = ks ? 'badge badge-red' : 'badge badge-green';
    document.getElementById('ks-value').textContent = ks ? 'AKTIV' : 'INAKTIV';
    document.getElementById('ks-value').className = 'ks-value ' + (ks ? 'ks-on' : 'ks-off');
    document.getElementById('ks-reason').textContent = d.killswitch_reason || (ks ? 'Aktiv' : 'Kein Auslöser erkannt');

    // Shadow mode
    const sm = d.shadow_mode_active;
    document.getElementById('badge-shadow').textContent = sm ? '🟡 Shadow-Modus aktiv' : '⚪ Shadow-Modus inaktiv';
    document.getElementById('badge-shadow').className = sm ? 'badge badge-yellow' : 'badge';
    document.getElementById('sm-value').textContent = sm ? 'AKTIV' : 'INAKTIV (Server-Env)';
    document.getElementById('sm-value').className = 'ks-value ' + (sm ? 'ks-on' : 'ks-off');

    // CE
    document.getElementById('ce-value').textContent = ks ? 'DEAKTIVIERT' : 'DEV / Shadow aktiv';
    document.getElementById('ce-value').className = 'ks-value ' + (ks ? 'ks-on' : 'ks-off');
  } catch(e) {
    document.getElementById('badge-ts').textContent = 'Verbindungsfehler';
  }
}

async function loadGitLog() {
  try {
    const r = await fetch('/api/git');
    const d = await r.json();
    renderGitLog(d.entries || []);
  } catch(e) {
    renderGitLog([{sha:'n/a',msg:'Git-Log nicht verfügbar'}]);
  }
}

async function refreshAll() {
  const btn = document.getElementById('refresh-btn');
  btn.innerHTML = '<span class="spinner"></span>Lädt…';
  btn.disabled = true;
  await Promise.all([loadStatus(), loadGitLog()]);
  btn.innerHTML = '↻ Aktualisieren';
  btn.disabled = false;
}

function toggleTheme() {
  const root = document.documentElement;
  const cur = root.getAttribute('data-theme');
  root.setAttribute('data-theme', cur === 'dark' ? 'light' : 'dark');
  try { localStorage.setItem('hcc-theme', root.getAttribute('data-theme')); } catch(e){}
}

// Init
try {
  const t = localStorage.getItem('hcc-theme');
  if (t) document.documentElement.setAttribute('data-theme', t);
} catch(e){}
renderCaps();
renderReqs();
loadStatus();
loadGitLog();
renderGitLog([
  {sha:"e783708",msg:"fix(hermes-cap): fix verify_chain() tuple return type in audit tests"},
  {sha:"b2cc634",msg:"fix(hermes-cap): fix pilot test suite — correct exception types, AuditLog API, forbidden terms"},
  {sha:"2b56005",msg:"feat(hermes-cap): pilot phase — shadow mode, symlink fix, dynamic generator, 20-req test suite"},
  {sha:"9e1a1b9",msg:"fix(hermes): use registry.store.CapabilityStore in killswitch test"},
  {sha:"34cf718",msg:"hermes: 7-Punkte-Abnahme — LOW-01/02, sha256sum, kill switch"},
]);

setInterval(loadStatus, 30000);
</script>
</body>
</html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # suppress access logs

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False, indent=2).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, html):
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/":
            self.send_html(DASHBOARD_HTML)
        elif path == "/api/status":
            self.send_json(get_system_status())
        elif path == "/api/capabilities":
            self.send_json({"capabilities": PILOT_CAPABILITIES, "count": len(PILOT_CAPABILITIES)})
        elif path == "/api/testresults":
            self.send_json(PILOT_TEST_RESULTS)
        elif path == "/api/requirements":
            self.send_json({"requirements": PILOT_REQUIREMENTS, "fulfilled": len(PILOT_REQUIREMENTS)})
        elif path == "/api/git":
            self.send_json({"entries": get_live_git_log()})
        elif path == "/api/registry":
            if os.path.exists(REGISTRY_PATH):
                try:
                    with open(REGISTRY_PATH) as f:
                        self.send_json(json.load(f))
                except Exception as e:
                    self.send_json({"error": str(e)}, 500)
            else:
                self.send_json({"error": "Registry nicht gefunden", "path": REGISTRY_PATH}, 404)
        elif path == "/health":
            self.send_json({"ok": True, "pid": os.getpid()})
        else:
            self.send_json({"error": "Not found"}, 404)


if __name__ == "__main__":
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer((BIND_HOST, BIND_PORT), Handler) as srv:
        print(f"HERMES Capability Center running on http://{BIND_HOST}:{BIND_PORT}/")
        print(f"Tailscale URL: http://{BIND_HOST}:{BIND_PORT}/")
        srv.serve_forever()
