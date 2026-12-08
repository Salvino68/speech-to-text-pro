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

Usage:  see main().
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


def one_run(out_dir: Path, model: str, idx: int, commit: str, phase: str,
            exclusive: bool = True) -> dict:
    if exclusive:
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
    mr = job.get("model_result") or {}
    fz = job.get("finalization")
    reached_review = bool(mr)
    # benchmark numbers of the MODEL's own code: from model_result if a review happened,
    # otherwise the last benchmark the model's code produced (if it got that far)
    alone_p = mr.get("precision") if reached_review else b.get("precision")
    alone_r = mr.get("recall_grosse_spitzen") if reached_review else b.get("recall_grosse_spitzen")
    alone_bench = mr.get("benchmark_bestanden") if reached_review else bool(b.get("passed"))
    t_model_done = None
    if reached_review and mr.get("zeit"):
        t_model_done = round((datetime.fromisoformat(mr["zeit"].replace("Z", "+00:00"))
                              - datetime.fromisoformat(job["created_at"].replace("Z", "+00:00"))).total_seconds())
    return {
        "model": model, "run": idx, "phase": phase, "framework_commit": commit, "started": start_iso,
        "parallel_zum_dienst": not exclusive,
        "status": job["status"], "status_reason": job["status_reason"][:400],
        "fehlerart": job.get("failure_kind"),
        "technisches_limit": job.get("failure_kind") == "technisches_limit",
        "abgeschnittene_antworten": job.get("truncated_calls", 0),
        # ── Phase A: what the model achieved on its own ──
        "modell_allein": {
            "pruefungsreif_ohne_codex": job.get("origin") == "modell_eigenstaendig",
            "eigene_tests_bestanden": bool(job.get("verified")) or reached_review,
            "benchmark_bestanden": bool(alone_bench),
            "precision": alone_p, "recall_grosse_spitzen": alone_r,
            "erste_pruefung_bestanden": mr.get("pruefung_bestanden"),
            "korrekturversuche": sum(1 for c in calls if c["purpose"] == "reparatur"),
            "neuentwuerfe": job.get("redesigns", 0),
            "testkorrekturen_durch_modell": len(job.get("test_revisions") or []),
            "modellanfragen": len(calls),
            "dauer_modell_s": round(sum(c["duration_s"] for c in calls)),
            "dauer_bis_modellergebnis_s": t_model_done,
            "prompt_tokens": job["model"]["prompt_tokens"],
            "completion_tokens": job["model"]["completion_tokens"],
        },
        # ── Phase B: after the controlled Codex finalisation ──
        "nach_codex": {
            "finalisierung_versucht": any(e["type"] in ("FINALISIERT", "FINALISIERUNG_ABGELEHNT",
                                                        "NICHT_BEHEBBAR", "FINALISIERUNG_FEHLT")
                                          for e in job["events"]),
            "finalisierung_gelungen": bool(fz),
            "benchmark_bestanden": bool(b.get("passed")) if fz else None,
            "precision": b.get("precision") if fz else None,
            "recall_grosse_spitzen": b.get("recall_grosse_spitzen") if fz else None,
            "tests_vorher_nachher": [fz["tests_anzahl_vorher"], fz["tests_anzahl_nachher"]] if fz else None,
            "abschlusspruefung_bestanden": (job["reviews"][-1]["passed"]
                                            if fz and len(job.get("reviews") or []) > 1 else None),
            "codex_aufrufe": job["codex"]["calls"], "codex_tokens": job["codex"]["tokens"],
            "codex_dauer_s": round(job["codex"]["duration_s"]),
        },
        "ergebnis": job.get("origin") or ("technisches_limit" if job.get("failure_kind") == "technisches_limit"
                                          else "nicht_pruefungsreif"),
        "vorlage_an_mission_control": job["status"] == "awaiting_approval",
        "dauer_gesamt_s": round(wall),
        "jarvis_unterbrechungen": sum(c["jarvis_interruptions"] for c in calls),
        "vorher": before,
        "nachher": {"hermes_geladen": loaded(11434), "sprache_geladen": loaded(11436),
                    "mem_available_gb": mem_available_gb()},
        "jarvis_probe": probe.summary(), "koordinator_ereignisse": coordinator_events(start_iso),
        "job_file": str(data_dir / "jobs" / f"{job['id']}.json"),
    }


def _f1(p, r):
    p, r = p or 0.0, r or 0.0
    return round(2 * p * r / (p + r), 3) if p + r else 0.0


def rank_alone(r: dict) -> tuple:
    """
    Model's OWN development quality (higher is better), fixed before the runs:
    review-ready without Codex > own benchmark passed > F1 on the benchmark >
    own tests passed > fewer repair attempts > shorter time. Technical limit
    overruns are not ranked as professional failures: they sort last but are
    reported in their own column.
    """
    a = r.get("modell_allein") or {}
    return (bool(a.get("pruefungsreif_ohne_codex")), bool(a.get("benchmark_bestanden")),
            _f1(a.get("precision"), a.get("recall_grosse_spitzen")), bool(a.get("eigene_tests_bestanden")),
            -(a.get("korrekturversuche") or 0), -(r.get("dauer_gesamt_s") or 10 ** 9))


def rank_final(r: dict) -> tuple:
    """Quality of the end result including Codex finalisation (higher is better)."""
    a, c = r.get("modell_allein") or {}, r.get("nach_codex") or {}
    p = c.get("precision") if c.get("finalisierung_gelungen") else a.get("precision")
    rc = c.get("recall_grosse_spitzen") if c.get("finalisierung_gelungen") else a.get("recall_grosse_spitzen")
    return (bool(r.get("vorlage_an_mission_control")), _f1(p, rc),
            bool(a.get("pruefungsreif_ohne_codex")), -(r.get("dauer_gesamt_s") or 10 ** 9))


def record(out_dir: Path, model: str, idx: int, commit: str, phase: str, exclusive: bool) -> dict:
    print(f"[{datetime.now():%d. %H:%M:%S}] start {phase} {model} run {idx}", flush=True)
    try:
        res = one_run(out_dir, model, idx, commit, phase, exclusive)
    except Exception as exc:  # noqa: BLE001 - recorded, comparison continues
        res = {"model": model, "run": idx, "phase": phase, "status": "harness_error",
               "status_reason": f"{type(exc).__name__}: {exc}", "ergebnis": "messfehler"}
    with open(out_dir / "results.jsonl", "a") as fh:
        fh.write(json.dumps(res, ensure_ascii=False) + "\n")
    a = res.get("modell_allein") or {}
    print(f"[{datetime.now():%d. %H:%M:%S}] {model} run {idx}: {res['status']} -> {res.get('ergebnis')} "
          f"| allein P={a.get('precision')} R={a.get('recall_grosse_spitzen')} | {res.get('dauer_gesamt_s')} s",
          flush=True)
    return res


def main():
    """
    model_comparison.py <out_dir> --cloud <m>... --local <m>...

    Prescreen only: one run per model under uniform conditions. Cloud models use no
    local GPU, so their runs may overlap with the service's own queue (flagged in
    every result); local models run only while the service is idle.
    The script ENDS after the prescreen and writes both rankings. It never starts a
    main comparison by itself - that is a separate, explicitly started step.
    """
    out_dir = Path(sys.argv[1])
    rest = sys.argv[2:]
    cloud = rest[rest.index("--cloud") + 1:rest.index("--local")]
    local = rest[rest.index("--local") + 1:]
    out_dir.mkdir(parents=True, exist_ok=True)
    commit = subprocess.run(["git", "-C", str(ROOT), "log", "-1", "--format=%h"],
                            capture_output=True, text=True).stdout.strip()
    pre = [record(out_dir, m, 1, commit, "vorauswahl", exclusive=False) for m in cloud]
    pre += [record(out_dir, m, 1, commit, "vorauswahl", exclusive=True) for m in local]
    (out_dir / "vorauswahl.json").write_text(json.dumps({
        "framework_commit": commit,
        "rangfolge_modell_allein": [
            {"model": r["model"], "schluessel": list(rank_alone(r)), "ergebnis": r.get("ergebnis")}
            for r in sorted(pre, key=rank_alone, reverse=True)],
        "rangfolge_nach_codex": [
            {"model": r["model"], "schluessel": list(rank_final(r)), "ergebnis": r.get("ergebnis")}
            for r in sorted(pre, key=rank_final, reverse=True)],
        "technische_limitueberschreitungen": [r["model"] for r in pre if r.get("technisches_limit")],
    }, ensure_ascii=False, indent=1))
    print("VORAUSWAHL FERTIG - kein automatischer Hauptvergleich", flush=True)


if __name__ == "__main__":
    main()
