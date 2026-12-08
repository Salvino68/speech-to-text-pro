#!/usr/bin/env python3
"""
HERMES Capability Center — v4 (HTTP layer only).

All development logic lives in hermes_cap.autonomy.pipeline. This file serves
the UI and a small JSON API. It contains no requirement patterns, no code
templates, no simulated progress and no approval logic of its own:

  * development  -> Pipeline.start()   (real model, real sandbox, real review)
  * try it out   -> Pipeline.demo()    (bwrap sandbox only)
  * approval     -> Pipeline.approve() (Ed25519, fail closed)
"""

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

_HERE = Path(__file__).resolve().parent
_HERMES_ROOT = _HERE.parent
sys.path.insert(0, str(_HERMES_ROOT))

from hermes_cap.autonomy.pipeline import BENCHMARKS, Pipeline, QueueFull  # noqa: E402
from hermes_cap.killswitch import (  # noqa: E402
    is_capability_expansion_enabled, is_shadow_mode_enabled,
)
from hermes_cap.registry.schema import cap_to_dict  # noqa: E402

DATA_DIR = Path(os.environ.get("HERMES_CAP_DATA") or (_HERMES_ROOT / "data" / "center"))
MAX_BODY = 1_000_000
MAX_DESCRIPTION = 4000

_pipeline: Pipeline = None
_status_cache = {"at": 0.0, "llm": None}
_status_lock = threading.Lock()
_demo_slots = threading.BoundedSemaphore(2)


def _git_head() -> str:
    try:
        r = subprocess.run(["git", "log", "-1", "--format=%h %s"], capture_output=True,
                           text=True, timeout=5, cwd=str(_HERMES_ROOT))
        return r.stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def system_status() -> dict:
    with _status_lock:
        if time.monotonic() - _status_cache["at"] > 15 or _status_cache["llm"] is None:
            _status_cache["llm"] = _pipeline.llm.status()
            _status_cache["at"] = time.monotonic()
        llm = _status_cache["llm"]
    shadow, shadow_reason = is_shadow_mode_enabled()
    enabled, ks_reason = is_capability_expansion_enabled()
    ok, broken_at = _pipeline.audit.verify_chain()
    return {
        "version": "v4",
        "source_commit": _git_head(),
        "shadow_mode": shadow, "shadow_reason": shadow_reason,
        "killswitch_active": not enabled, "killswitch_reason": ks_reason,
        "model": llm,
        "sandbox_available": _pipeline.sandbox.available(),
        "codex_available": _pipeline.reviewer.available(),
        "mc_public_key_configured": _pipeline.mc_public_key() is not None,
        "freigabe_bereit": _pipeline.freigabe_bereit()[0],
        "freigabe_fehlend": _pipeline.freigabe_bereit()[1],
        "audit_chain_ok": ok, "audit_broken_at": broken_at,
        "data_dir": str(DATA_DIR),
        "benchmarks": sorted(BENCHMARKS),
    }


def _job_summary(job: dict) -> dict:
    keys = ("id", "description", "status", "status_reason", "stage", "stage_since",
            "created_at", "updated_at", "cap_id", "version", "acceptance")
    out = {k: job.get(k) for k in keys}
    out["model"] = job["model"].get("name")
    out["name"] = (job.get("spec") or {}).get("name")
    out["origin"] = job.get("origin")
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "HermesCapabilityCenter/4"
    timeout = 30                      # socket timeout: slow or stalled clients are dropped
    allowed_hosts: frozenset = frozenset()

    def _host_ok(self) -> bool:
        """Fixed Host allowlist (also defeats DNS rebinding)."""
        if (self.headers.get("Host") or "").lower() in self.allowed_hosts:
            return True
        self._send(421, {"error": "unbekannter Host"})
        return False

    def log_message(self, fmt, *args):  # quiet; systemd journal stays readable
        pass

    def _send(self, code: int, body, content_type="application/json; charset=utf-8"):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self):
        """Parsed JSON body, or None after an error response has been sent."""
        # Same-origin JSON only: blocks cross-site form posts from other pages.
        media_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if media_type != "application/json":
            self._send(415, {"error": "Content-Type application/json erforderlich"})
            return None
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc.lower() not in self.allowed_hosts:
            self._send(403, {"error": "fremde Herkunft nicht erlaubt"})
            return None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self._send(413, {"error": "Anfrage zu gross"})
            return None
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send(400, {"error": "ungueltiges JSON"})
            return None
        if not isinstance(body, dict):
            self._send(400, {"error": "JSON-Objekt erwartet"})
            return None
        return body

    def do_GET(self):
        if not self._host_ok():
            return
        path = urlparse(self.path).path.rstrip("/")
        if path == "":
            self._send(200, (_HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif path == "/health":
            self._send(200, {"ok": True})
        elif path == "/api/status":
            self._send(200, system_status())
        elif path == "/api/jobs":
            self._send(200, [_job_summary(j) for j in _pipeline.jobs.list()])
        elif path.startswith("/api/jobs/"):
            job = _pipeline.jobs.get(path.split("/")[3])
            self._send(200, job) if job else self._send(404, {"error": "Auftrag nicht gefunden"})
        elif path == "/api/statistik":
            self._send(200, _pipeline.statistics())
        elif path == "/api/registry":
            self._send(200, [cap_to_dict(c) for c in _pipeline.store.list_all()])
        elif path == "/api/audit":
            entries = _pipeline.audit.read_all()
            ok, broken_at = _pipeline.audit.verify_chain()
            self._send(200, {"chain_ok": ok, "broken_at": broken_at,
                             "count": len(entries), "entries": entries[-200:]})
        else:
            self._send(404, {"error": "nicht gefunden"})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        parts = path.split("/")
        if not self._host_ok():
            return
        body = self._json_body()
        if body is None:
            return
        if path == "/api/develop":
            desc = body.get("description")
            acceptance = body.get("acceptance") or None
            if not isinstance(desc, str) or not desc.strip():
                return self._send(400, {"error": "Bitte beschreiben Sie die gewuenschte Faehigkeit."})
            if len(desc) > MAX_DESCRIPTION:
                return self._send(400, {"error": f"Beschreibung zu lang (max. {MAX_DESCRIPTION} Zeichen)."})
            if acceptance is not None and acceptance not in BENCHMARKS:
                return self._send(400, {"error": "unbekannter Abnahme-Benchmark"})
            enabled, reason = is_capability_expansion_enabled()
            if not enabled:
                return self._send(423, {"error": f"Kill Switch aktiv: {reason}"})
            try:
                job = _pipeline.start(desc.strip(), acceptance)
            except QueueFull as exc:
                return self._send(429, {"error": str(exc)})
            return self._send(202, {"job_id": job["id"]})
        if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "demo":
            if not _demo_slots.acquire(blocking=False):
                return self._send(429, {"ok": False, "error": "Es laufen bereits Probelaeufe. Bitte kurz warten."})
            try:
                return self._send(200, _pipeline.demo(parts[3], body.get("input"), body.get("params") or {}))
            finally:
                _demo_slots.release()
        if len(parts) == 5 and parts[1:3] == ["api", "jobs"] and parts[4] == "approve":
            token, approved_at = body.get("token"), body.get("approved_at")
            if not isinstance(token, str) or not isinstance(approved_at, str):
                return self._send(400, {"ok": False, "error": "token und approved_at erforderlich"})
            status, result = _pipeline.approve(parts[3], approved_at.strip(), token.strip(),
                                               str(body.get("notes") or ""))
            return self._send(status, result)
        self._send(404, {"error": "nicht gefunden"})


def main():
    global _pipeline
    host = sys.argv[1] if len(sys.argv) > 1 else "127.0.0.1"
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 9090
    _pipeline = Pipeline(DATA_DIR)
    extra = [h.strip().lower() for h in os.environ.get("HERMES_CAP_ALLOWED_HOSTS", "").split(",") if h.strip()]
    Handler.allowed_hosts = frozenset([f"{host}:{port}".lower()] + extra)
    st = system_status()
    print(f"HERMES Capability Center v4 — {host}:{port}")
    print(f"  Shadow-Modus: {'AKTIV' if st['shadow_mode'] else 'AUS'}"
          f" | Kill Switch: {'AKTIV' if st['killswitch_active'] else 'aus'}")
    print(f"  Modell: {st['model'].get('model')} verfuegbar={st['model']['available']}"
          f" | Sandbox={st['sandbox_available']} | Codex={st['codex_available']}"
          f" | MC-Schluessel={st['mc_public_key_configured']}", flush=True)
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
