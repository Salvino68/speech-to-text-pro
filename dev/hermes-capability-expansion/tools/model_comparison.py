#!/usr/bin/env python3
"""
Controlled model comparison on the electricity-spike requirement.

Measurement script only — it changes nothing in the framework and does not
touch the running Capability Center service. Every run uses

  * the identical requirement text and the identical, immutable acceptance
    benchmark (hermes_cap/benchmarks/electricity.py; the developing model never
    sees it and cannot change it),
  * the identical framework code (git commit recorded in the result),
  * identical repair budgets, token limits, temperature and reasoning settings,
  * a fresh, empty data directory (empty registry),
  * NO system context: the interface inventory normally added to the analysis
    prompt is replaced by an empty list for ALL models, so that nothing about
    this installation is sent to a cloud model and conditions stay identical.

Model access goes through Mission Control's model_coordinator.hintergrund_chat
for every model (local and cloud), so JARVIS keeps priority throughout.

Usage:  model_comparison.py <out_dir> <runs_per_model> <model> [<model> ...]
"""

import json
import os
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hermes_cap.autonomy import pipeline as pl  # noqa: E402
from hermes_cap.llm.client import LLMClient, LLMResult, LLMUnavailable  # noqa: E402

REQUIREMENT = ("HERMES soll ungewöhnliche Stromverbrauchsspitzen anhand historischer "
               "Verbrauchsdaten erkennen und verständlich erklären.")
CENTER = os.environ.get("HERMES_CENTER_URL", "http://100.108.47.99:9090")
COORD_LOG = Path("/home/andreas/HERMES_DATA/mission_control/model_coordinator.jsonl")
NUM_CTX = 32768
_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _NoInventory:
    """Replaces GapAnalyzer: no installation details in any prompt."""
    def __init__(self, *a, **k):
        pass

    def scan_mcp_coverage(self):
        return {}

    def scan_native_cli(self):
        return {}, []


pl.GapAnalyzer = _NoInventory


class ComparisonClient(LLMClient):
    """LLMClient with a fixed model name; everything else identical."""

    def __init__(self, model: str):
        super().__init__()
        self._model = model

    def status(self):
        st = super().status()
        if st["model"] is None:
            return st
        mc = self._coordinator()
        names = {m.get("name") for m in mc._req(mc.INSTANZEN["hermes"], "/api/tags", timeout=5).get("models", [])}
        if self._model not in names:
            return {"available": False, "model": self._model, "reason": "Modell nicht verfuegbar"}
        return {"available": True, "model": self._model, "reason": "",
                "via": "mission_control.model_coordinator.hintergrund_chat"}

    def chat(self, system, user, *, purpose, think=True, json_format=False, frist_s=900,
             temperature=0.2, max_tokens=8000):
        mc = self._coordinator()
        body = {
            "model": self._model, "think": bool(think),
            "keep_alive": getattr(mc, "WARM_KEEP_ALIVE", "3m"),
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "options": {"temperature": temperature, "num_predict": max_tokens, "num_ctx": NUM_CTX},
        }
        if json_format:
            body["format"] = "json"
        started = time.monotonic()
        try:
            resp = mc.hintergrund_chat(body, quelle=f"modellvergleich:{purpose}",
                                       timeout=frist_s, frist_s=frist_s)
        except TimeoutError as exc:
            raise LLMUnavailable(f"zurueckgestellt/Frist ({exc})") from exc
        except Exception as exc:  # noqa: BLE001
            raise LLMUnavailable(f"{type(exc).__name__}: {exc}") from exc
        msg = resp.get("message") or {}
        text = (msg.get("content") or "").strip()
        if not text:
            if resp.get("done_reason") == "length":
                text = "(Antwort leer: Token-Limit waehrend des Nachdenkens erreicht)"
            else:
                raise LLMUnavailable("leere Antwort")
        return LLMResult(text, resp.get("model") or self._model,
                         int(resp.get("prompt_eval_count") or 0), int(resp.get("eval_count") or 0),
                         time.monotonic() - started, int(resp.get("hermes_unterbrechungen") or 0),
                         len(msg.get("thinking") or ""), resp.get("done_reason") == "length")


def _get(url, timeout=5):
    t = time.monotonic()
    try:
        with _OPEN.open(url, timeout=timeout) as r:
            data = r.read()
        return (time.monotonic() - t) * 1000, data
    except Exception:  # noqa: BLE001
        return None, b""


def loaded(port):
    _, data = _get(f"http://127.0.0.1:{port}/api/ps")
    try:
        return sorted(m["name"] for m in json.loads(data).get("models", []))
    except Exception:  # noqa: BLE001
        return None


def mem_available_gb():
    for line in open("/proc/meminfo"):
        if line.startswith("MemAvailable"):
            return round(int(line.split()[1]) / 1048576, 1)


class JarvisProbe(threading.Thread):
    """Passive responsiveness probe of the JARVIS model services (no generation)."""
    TARGETS = {"sprach_ollama_11436": "http://127.0.0.1:11436/api/ps",
               "jarvis3_llm_11450": "http://127.0.0.1:11450/health"}

    def __init__(self):
        super().__init__(daemon=True)
        self.stop = threading.Event()
        self.samples = {k: [] for k in self.TARGETS}
        self.failures = {k: 0 for k in self.TARGETS}
        self.voice_models = set()
        self.min_mem = mem_available_gb()

    def run(self):
        while not self.stop.wait(20):
            for name, url in self.TARGETS.items():
                ms, _ = _get(url, timeout=5)
                if ms is None:
                    self.failures[name] += 1
                else:
                    self.samples[name].append(ms)
            v = loaded(11436)
            if v is not None:
                self.voice_models.add(tuple(v))
            self.min_mem = min(self.min_mem, mem_available_gb())

    def summary(self):
        out = {"min_mem_available_gb": self.min_mem,
               "sprachmodell_durchgehend_geladen": all(len(v) > 0 for v in self.voice_models)
               if self.voice_models else None}
        for k, s in self.samples.items():
            out[k] = {"proben": len(s), "fehlgeschlagen": self.failures[k],
                      "median_ms": round(statistics.median(s), 1) if s else None,
                      "max_ms": round(max(s), 1) if s else None}
        return out


def coordinator_events(since_iso):
    counts = {}
    try:
        for line in COORD_LOG.read_text().splitlines()[-5000:]:
            e = json.loads(line)
            if e.get("ts", "") >= since_iso:
                key = f"{e.get('event')}|{str(e.get('quelle', '')).split(':')[0]}"
                counts[key] = counts.get(key, 0) + 1
    except Exception:  # noqa: BLE001
        pass
    return counts


def wait_for_idle_center():
    """Never overlap with the service's own jobs (controlled conditions)."""
    while True:
        _, data = _get(CENTER + "/api/jobs", timeout=10)
        try:
            busy = [j for j in json.loads(data) if j["status"] in ("queued", "running")]
        except Exception:  # noqa: BLE001
            busy = []
        if not busy:
            return
        time.sleep(60)


def one_run(out_dir: Path, model: str, idx: int, commit: str) -> dict:
    wait_for_idle_center()
    safe = model.replace(":", "_").replace("/", "_")
    data_dir = out_dir / f"{safe}_run{idx}"
    before = {"hermes_geladen": loaded(11434), "sprache_geladen": loaded(11436),
              "mem_available_gb": mem_available_gb()}
    start_iso = datetime.now().isoformat(timespec="seconds")
    probe = JarvisProbe()
    probe.start()
    t0 = time.monotonic()
    p = pl.Pipeline(data_dir, llm=ComparisonClient(model), source_root=ROOT)
    job = p.new_job(REQUIREMENT, "electricity")
    p.run(job["id"])
    wall = time.monotonic() - t0
    probe.stop.set()
    job = p.jobs.get(job["id"])
    calls = job["model"]["calls"]
    b = job.get("benchmark") or {}
    return {
        "model": model, "run": idx, "framework_commit": commit, "started": start_iso,
        "status": job["status"], "status_reason": job["status_reason"][:400],
        "erfolg_pipeline": job["status"] == "awaiting_approval",
        "benchmark_bestanden": bool(b.get("passed")),
        "precision": b.get("precision"), "recall_grosse_spitzen": b.get("recall_grosse_spitzen"),
        "falsch_positiv": b.get("falsch_positiv_gesamt"), "falsch_negativ": b.get("falsch_negativ_gross"),
        "kontext_spitzen": b.get("kontext_spitzen_erkannt_info"),
        "kriterien_verletzt": [k for k, v in (b.get("kriterien") or {}).items() if not v],
        "dauer_gesamt_s": round(wall), "dauer_modell_s": round(sum(c["duration_s"] for c in calls)),
        "modellanfragen": len(calls),
        "korrekturversuche": sum(1 for c in calls if c["purpose"] == "reparatur"),
        "neuentwuerfe": job.get("redesigns", 0), "testkorrekturen": len(job.get("test_revisions") or []),
        "abgeschnittene_antworten": sum(1 for c in calls if c.get("truncated")),
        "prompt_tokens": job["model"]["prompt_tokens"], "completion_tokens": job["model"]["completion_tokens"],
        "jarvis_unterbrechungen": sum(c["jarvis_interruptions"] for c in calls),
        "codex_pruefung": (job.get("review") or {}).get("passed"),
        "vorher": before,
        "nachher": {"hermes_geladen": loaded(11434), "sprache_geladen": loaded(11436),
                    "mem_available_gb": mem_available_gb()},
        "jarvis_probe": probe.summary(), "koordinator_ereignisse": coordinator_events(start_iso),
        "job_file": str(data_dir / "jobs" / f"{job['id']}.json"),
    }


def main():
    out_dir, runs, models = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3:]
    out_dir.mkdir(parents=True, exist_ok=True)
    commit = subprocess.run(["git", "-C", str(ROOT), "log", "-1", "--format=%h"],
                            capture_output=True, text=True).stdout.strip()
    results_file = out_dir / "results.jsonl"
    for idx in range(1, runs + 1):          # round-robin: no model gets only one time of day
        for model in models:
            print(f"[{datetime.now():%H:%M:%S}] start {model} run {idx}", flush=True)
            try:
                res = one_run(out_dir, model, idx, commit)
            except Exception as exc:  # noqa: BLE001 - recorded, comparison continues
                res = {"model": model, "run": idx, "status": "harness_error",
                       "status_reason": f"{type(exc).__name__}: {exc}"}
            with open(results_file, "a") as fh:
                fh.write(json.dumps(res, ensure_ascii=False) + "\n")
            print(f"[{datetime.now():%H:%M:%S}] {model} run {idx}: {res['status']} "
                  f"P={res.get('precision')} R={res.get('recall_grosse_spitzen')} "
                  f"{res.get('dauer_gesamt_s')} s", flush=True)
    print("FERTIG", flush=True)


if __name__ == "__main__":
    main()
