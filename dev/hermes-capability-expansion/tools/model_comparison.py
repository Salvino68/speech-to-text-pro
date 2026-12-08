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

TASKS = {   # acceptance benchmark -> requirement in natural language (synthetic data only)
    "electricity": "HERMES soll ungewöhnliche Stromverbrauchsspitzen anhand historischer "
                   "Verbrauchsdaten erkennen und verständlich erklären.",
    "calendar": "HERMES soll in meiner Terminliste Überschneidungen finden und freie Zeitfenster vorschlagen.",
    "subscriptions": "HERMES soll aus meinen Kontoumsätzen wiederkehrende Abos und Daueraufträge "
                     "erkennen und deren jährliche Kosten ausrechnen.",
    "ha_history": "JARVIS soll historische Sensordaten aus Home Assistant universell auswerten können: "
                  "Temperaturverläufe, Luftfeuchtigkeit und Energieverbrauch über frei wählbare Zeiträume, "
                  "mit statistischer Auswertung und grafischer Darstellung des Verlaufs.",
}
BIG_MODEL_BYTES = 2 * 1024 ** 3      # anything larger counts as a "large model" on the main instance
MIN_FREE_GB = 24                     # free memory required before a local comparison model is loaded
EXCLUSIVE_WAIT_S = 1500
CENTER = os.environ.get("HERMES_CENTER_URL", "http://100.108.47.99:9090")
COORD_LOG = Path("/home/andreas/HERMES_DATA/mission_control/model_coordinator.jsonl")
NUM_CTX = 32768
_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))


LOCAL_COMPARISON_MODELS = set()      # filled in main(): local models started by this script
GUARD_WAITS = []                     # one entry per 20 s the memory guard had to wait
MAIN_UNLOADS = []                    # times the HERMES main model was unloaded to avoid a double load
MAIN_MODEL_GRACE_S = 360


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

    @property
    def is_cloud(self) -> bool:
        return self._model.endswith(":cloud")

    def _other_big_models(self, mc) -> list:
        try:
            ps = mc._req(mc.INSTANZEN["hermes"], "/api/ps", timeout=5).get("models", [])
        except Exception:  # noqa: BLE001
            return []
        return [m["name"] for m in ps if m.get("name") != self._model
                and int(m.get("size") or 0) > BIG_MODEL_BYTES]

    def _wait_exclusive(self, mc) -> None:
        """
        Local comparison models must not be loaded next to another large model (in the
        prescreen two were loaded at once and free memory fell to 1.1 GB).
          * our own comparison models from an earlier run are unloaded by us,
          * for Mission Control's main model we first wait MAIN_MODEL_GRACE_S for its
            own keep-alive to expire; only if it is still loaded then, and no
            interactive/JARVIS request is active, it is unloaded (the coordinator
            reloads it on demand). Every such unload is counted in the result.
        """
        if self.is_cloud:
            return
        deadline = time.monotonic() + EXCLUSIVE_WAIT_S
        while True:
            others = self._other_big_models(mc)
            waited = EXCLUSIVE_WAIT_S - (deadline - time.monotonic())
            for name in others:
                if name != mc.HERMES_MODELL and name in LOCAL_COMPARISON_MODELS:
                    mc._entladen(mc.INSTANZEN["hermes"], name)
                elif name == mc.HERMES_MODELL and waited >= MAIN_MODEL_GRACE_S and not mc.interaktiv_aktiv():
                    mc._entladen(mc.INSTANZEN["hermes"], name)
                    MAIN_UNLOADS.append(self._model)
            loaded_self = self._model in (loaded(11434) or [])
            if not self._other_big_models(mc) and (loaded_self or mem_available_gb() >= MIN_FREE_GB):
                return
            if time.monotonic() > deadline:
                raise LLMUnavailable("Speicherschutz: ein anderes grosses Modell blieb geladen bzw. zu wenig "
                                     "freier Arbeitsspeicher - Modell wird nicht zusaetzlich geladen")
            GUARD_WAITS.append(self._model)
            time.sleep(20)

    def chat(self, system, user, *, purpose, think=True, json_format=False, frist_s=900,
             temperature=0.2, max_tokens=8000):
        mc = self._coordinator()
        self._wait_exclusive(mc)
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


def make_client(model: str):
    """'bedrock:ergo-1.0' -> separater Entwicklungsadapter (Amazon Bedrock eu-north-1, kein Koordinator,
    kein JARVIS-Gateway); alles andere wie bisher ueber den Koordinator von Mission Control."""
    if "," in model:            # "A,B,C": A entwickelt; bei ausgeschoepftem Kontingent uebernimmt sofort B, dann C
        from hermes_cap.llm.fallback import FallbackClient
        return FallbackClient([(m, make_client(m)) for m in model.split(",")])
    if model.startswith("bedrock:"):
        from bedrock_ergo_client import BedrockErgoClient
        return BedrockErgoClient()
    return ComparisonClient(model)


def unload_own(model: str) -> None:
    """After a run, a local comparison model (never the HERMES main model) is unloaded again."""
    if "," in model:
        for m in model.split(","):
            unload_own(m)
        return
    if model.startswith("bedrock:"):
        return
    client = ComparisonClient(model)
    mc = client._coordinator()
    if not client.is_cloud and model != mc.HERMES_MODELL:
        mc._entladen(mc.INSTANZEN["hermes"], model)


def one_run(out_dir: Path, model: str, idx: int, commit: str, phase: str,
            exclusive: bool = True, task: str = "electricity") -> dict:
    if exclusive:
        wait_for_idle_center()
    safe = model.replace(":", "_").replace("/", "_").replace(",", "+")
    data_dir = out_dir / f"{safe}_{task}_run{idx}"
    GUARD_WAITS.clear()
    MAIN_UNLOADS.clear()
    before = {"hermes_geladen": loaded(11434), "sprache_geladen": loaded(11436),
              "mem_available_gb": mem_available_gb()}
    start_iso = datetime.now().isoformat(timespec="seconds")
    probe = JarvisProbe()
    probe.start()
    t0 = time.monotonic()
    p = pl.Pipeline(data_dir, llm=make_client(model), source_root=ROOT)
    job = p.new_job(TASKS[task], task)
    try:
        p.run(job["id"])
    finally:
        probe.stop.set()
        unload_own(model)
    wall = time.monotonic() - t0
    job = p.jobs.get(job["id"])
    calls = job["model"]["calls"]
    b = job.get("benchmark") or {}
    mr = job.get("model_result") or {}
    fz = job.get("finalization")
    reached_review = bool(mr)
    # benchmark numbers of the MODEL's own code: from model_result if a review happened,
    # otherwise the last benchmark the model's code produced (if it got that far)
    alone_p = mr.get("precision") if reached_review else b.get("precision")
    alone_r = mr.get("recall") if reached_review else b.get("recall")
    alone_bench = mr.get("benchmark_bestanden") if reached_review else bool(b.get("passed"))
    t_model_done = None
    if reached_review and mr.get("zeit"):
        t_model_done = round((datetime.fromisoformat(mr["zeit"].replace("Z", "+00:00"))
                              - datetime.fromisoformat(job["created_at"].replace("Z", "+00:00"))).total_seconds())
    return {
        "model": model, "run": idx, "auftrag": task, "phase": phase, "framework_commit": commit,
        "started": start_iso, "parallel_zum_dienst": not exclusive,
        "speicherschutz_wartezeit_s": 20 * len(GUARD_WAITS),
        "hauptmodell_entladen_fuer_vergleichsmodell": len(MAIN_UNLOADS),
        "status": job["status"], "status_reason": job["status_reason"][:400],
        "fehlerart": job.get("failure_kind"),
        "technisches_limit": job.get("failure_kind") == "technisches_limit",
        "abgeschnittene_antworten": job.get("truncated_calls", 0),
        # ── Phase A: what the model achieved on its own ──
        "modell_allein": {
            "pruefungsreif_ohne_codex": job.get("origin") == "modell_eigenstaendig",
            "eigene_tests_bestanden": bool(job.get("verified")) or reached_review,
            "benchmark_bestanden": bool(alone_bench),
            "precision": alone_p, "recall": alone_r,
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
            "recall": b.get("recall") if fz else None,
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
        # getrennt erfasst: Warteschlange, Modell-Rechenzeit, Modell-Wartezeit, Sandbox, Pruefung, Finalisierung, Rest
        "zeiten": job.get("zeiten") or {},
        "jarvis_unterbrechungen": sum(c.get("jarvis_interruptions") or 0 for c in calls),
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
            _f1(a.get("precision"), a.get("recall")), bool(a.get("eigene_tests_bestanden")),
            -(a.get("korrekturversuche") or 0), -(r.get("dauer_gesamt_s") or 10 ** 9))


def rank_final(r: dict) -> tuple:
    """Quality of the end result including Codex finalisation (higher is better)."""
    a, c = r.get("modell_allein") or {}, r.get("nach_codex") or {}
    p = c.get("precision") if c.get("finalisierung_gelungen") else a.get("precision")
    rc = c.get("recall") if c.get("finalisierung_gelungen") else a.get("recall")
    return (bool(r.get("vorlage_an_mission_control")), _f1(p, rc),
            bool(a.get("pruefungsreif_ohne_codex")), -(r.get("dauer_gesamt_s") or 10 ** 9))


def record(out_dir: Path, model: str, idx: int, commit: str, phase: str, exclusive: bool,
           task: str = "electricity") -> dict:
    print(f"[{datetime.now():%d. %H:%M:%S}] start {phase} {task} {model} run {idx}", flush=True)
    try:
        res = one_run(out_dir, model, idx, commit, phase, exclusive, task)
    except Exception as exc:  # noqa: BLE001 - recorded, comparison continues
        res = {"model": model, "run": idx, "auftrag": task, "phase": phase, "status": "harness_error",
               "status_reason": f"{type(exc).__name__}: {exc}", "ergebnis": "messfehler"}
    with open(out_dir / "results.jsonl", "a") as fh:
        fh.write(json.dumps(res, ensure_ascii=False) + "\n")
    a = res.get("modell_allein") or {}
    print(f"[{datetime.now():%d. %H:%M:%S}] {model} run {idx}: {res['status']} -> {res.get('ergebnis')} "
          f"| allein P={a.get('precision')} R={a.get('recall')} | {res.get('dauer_gesamt_s')} s",
          flush=True)
    return res


PREISE = {"bedrock:ergo-1.0": (1.0, 3.0)}      # $ je Mio Eingabe-/Ausgabe-Token (nur fuer die Kostenangabe)


def bilanz(out_dir: Path) -> str:
    """Automatische Auswertung direkt nach Abschluss: je Lauf Ergebnis, Qualitaet, Zeiten getrennt, Kosten."""
    lines = []
    f = out_dir / "results.jsonl"
    for z in (f.read_text(encoding="utf-8").splitlines() if f.exists() else []):
        r = json.loads(z)
        a = r.get("modell_allein") or {}
        ein, aus = a.get("prompt_tokens") or 0, a.get("completion_tokens") or 0
        preis = PREISE.get(str(r.get("model")).split(",")[0])
        kosten = " | %.3f $" % (ein / 1e6 * preis[0] + aus / 1e6 * preis[1]) if preis else ""
        lines.append(f"{r.get('model')} {r.get('auftrag')} | {r.get('status')} -> {r.get('ergebnis')} | Vorlage an MC: "
                     f"{r.get('vorlage_an_mission_control')} | gesamt {r.get('dauer_gesamt_s')} s | Token {ein}/{aus}{kosten}")
        lines.append("   allein: " + json.dumps(a, ensure_ascii=False))
        lines.append("   zeiten: " + json.dumps(r.get("zeiten"), ensure_ascii=False))
        lines.append("   grund : " + str(r.get("status_reason") or "")[:500].replace("\n", " "))
    return "\n".join(lines) + "\n"


def main():
    """
    model_comparison.py <out_dir> --tasks <task>... --models <model>...

    Main comparison: for every task (a different, previously unused development
    order with its own immutable hand-written benchmark) every model gets one run,
    task by task, model after model, never in parallel and only while the
    Capability Center service is idle. Nothing is selected or started afterwards.
    """
    out_dir = Path(sys.argv[1])
    rest = sys.argv[2:]
    tasks = rest[rest.index("--tasks") + 1:rest.index("--models")]
    models = rest[rest.index("--models") + 1:]
    assert all(t in TASKS for t in tasks), "unbekannter Auftrag"
    LOCAL_COMPARISON_MODELS.update(m for ms in models for m in ms.split(",") if not m.endswith(":cloud") and not m.startswith("bedrock:"))
    out_dir.mkdir(parents=True, exist_ok=True)
    commit = subprocess.run(["git", "-C", str(ROOT), "log", "-1", "--format=%h"],
                            capture_output=True, text=True).stdout.strip()
    for idx, task in enumerate(tasks, start=2):
        for model in models:
            record(out_dir, model, idx, commit, "hauptvergleich", True, task)
    print("HAUPTVERGLEICH FERTIG", flush=True)
    (out_dir / "bilanz.txt").write_text(bilanz(out_dir), encoding="utf-8")   # Auswertung unmittelbar danach
    print(bilanz(out_dir), flush=True)


if __name__ == "__main__":
    main()
