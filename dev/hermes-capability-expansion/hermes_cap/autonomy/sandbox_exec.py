"""
Sandbox execution of model-generated capability code.

Generated code only ever runs here: inside bwrap (no network, own PID/IPC
namespace, read-only system dirs, fresh tmpfs, no home directory, no host
data) with kernel resource limits. There is no unsandboxed fallback — if bwrap
is missing, ``SandboxRequired`` propagates and the job is blocked.

A small trusted runner (``_RUNNER``) is the only entry point inside the
sandbox. It reports through a nonce-tagged stdout line so that generated code
cannot forge a result by printing.
"""

import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time

from hermes_cap.registry.schema import BwrapPolicy, ResourceLimits
from hermes_cap.sandbox.bwrap_runner import BwrapRunner

PYTHON = "/usr/bin/python3"

SANDBOX_POLICY = BwrapPolicy(
    bind_ro=[], bind_rw=[], unshare_net=True, unshare_pid=True,
    unshare_ipc=True, new_session=True, die_with_parent=True,
)
SANDBOX_LIMITS = ResourceLimits(
    timeout_seconds=90, max_memory_mb=1024, max_output_bytes=2_000_000, max_cpu_seconds=60.0,
)

STUBS = {
    "stub_empty": "def run(input_text, params):\n    return {}\n",
    "stub_error": "def run(input_text, params):\n    return {\"error\": \"stub\"}\n",
}

_RUNNER = r'''
import io, json, os, signal, sys, traceback

mode, nonce, args = sys.argv[1], sys.argv[2], sys.argv[3:]
sys.argv = [sys.argv[0]]
WORKDIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, WORKDIR)
_real_out = sys.stdout
_captured = io.StringIO()
sys.stdout = _captured


def emit(obj):
    _real_out.write("\n" + nonce + json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    _real_out.flush()


class _Timeout(Exception):
    pass


def _alarm(signum, frame):
    raise _Timeout()


signal.signal(signal.SIGALRM, _alarm)


def _short_tb(exc, only_file=None):
    frames = traceback.extract_tb(exc.__traceback__)
    if only_file:
        frames = [f for f in frames if os.path.basename(f.filename) == only_file] or frames
    f = frames[-1] if frames else None
    where = "%s Zeile %s: %s" % (os.path.basename(f.filename), f.lineno, f.line) if f else ""
    return "%s: %s | %s" % (type(exc).__name__, str(exc)[:500], where)


def _load(name):
    import importlib
    return importlib.import_module(name)


try:
    if mode == "run":
        with open(os.path.join(WORKDIR, "input.txt"), encoding="utf-8") as fh:
            text = fh.read()
        with open(os.path.join(WORKDIR, "params.json"), encoding="utf-8") as fh:
            params = json.load(fh)
        cap = _load("capability")
        signal.alarm(30)
        out = cap.run(text, params)
        signal.alarm(0)
        if not isinstance(out, dict):
            emit({"ok": False, "error": "run() lieferte %s statt dict" % type(out).__name__})
        else:
            json.dumps(out)
            emit({"ok": True, "output": out, "printed": _captured.getvalue()[:2000]})
    elif mode == "test":
        target = _load(args[0])
        tests = _load("tests")
        kategorien = getattr(tests, "KATEGORIEN", {})
        if not isinstance(kategorien, dict):
            kategorien = {}
        results = []
        for name, fn in list(vars(tests).items()):
            if not name.startswith("test_") or not callable(fn):
                continue
            entry = {"name": name, "kategorie": str(kategorien.get(name, "unbekannt")),
                     "doc": (fn.__doc__ or "").strip()[:300], "passed": False, "detail": ""}
            try:
                signal.alarm(15)
                fn(target.run)
                signal.alarm(0)
                entry["passed"] = True
            except _Timeout:
                entry["detail"] = "Zeitlimit (15 s) ueberschritten"
            except AssertionError as exc:
                signal.alarm(0)
                entry["detail"] = _short_tb(exc, "tests.py")
            except Exception as exc:
                signal.alarm(0)
                entry["detail"] = "Ausnahme - " + _short_tb(exc)
            results.append(entry)
        emit({"ok": True, "tests": results})
    elif mode == "bench":
        cap = _load("capability")
        bench = _load(args[0])
        signal.alarm(60)
        report = bench.evaluate(cap.run)
        signal.alarm(0)
        emit({"ok": True, "benchmark": report})
    else:
        emit({"ok": False, "error": "unbekannter Modus"})
except _Timeout:
    emit({"ok": False, "error": "Zeitlimit ueberschritten"})
except BaseException as exc:
    emit({"ok": False, "error": _short_tb(exc)})
'''


class SandboxExecutor:
    """Runs capability code, generated tests and trusted benchmarks in bwrap."""

    def __init__(self, runner: BwrapRunner = None):
        self._bwrap = runner or BwrapRunner()

    @staticmethod
    def available() -> bool:
        return BwrapRunner.is_available()

    def _execute(self, mode: str, files: dict, args: list) -> dict:
        workdir = tempfile.mkdtemp(prefix="hermes_capdev_", dir="/tmp")
        nonce = secrets.token_hex(16)
        started = time.monotonic()
        info = {"sandbox": "bwrap", "network": "getrennt (unshare-net)", "mode": mode,
                "returncode": None, "duration_s": None, "error": None, "result": None,
                "stderr": ""}
        try:
            for name, content in {**files, "runner.py": _RUNNER}.items():
                if os.sep in name or name.startswith("."):
                    raise ValueError(f"unzulaessiger Dateiname {name!r}")
                with open(os.path.join(workdir, name), "w", encoding="utf-8") as fh:
                    fh.write(content)
            cmd = [PYTHON, "-I", "-B", os.path.join(workdir, "runner.py"), mode, nonce, *args]
            try:
                res = self._bwrap.run(SANDBOX_POLICY, cmd, SANDBOX_LIMITS,
                                      workdir=workdir, enforce_rlimits=True)
            except subprocess.TimeoutExpired:
                info["error"] = f"Zeitlimit der Sandbox ({SANDBOX_LIMITS.timeout_seconds} s) ueberschritten"
                return info
            except ValueError as exc:
                info["error"] = f"Ausgabe zu gross: {exc}"
                return info
            info["returncode"] = res["returncode"]
            info["stderr"] = res["stderr"][-1500:]
            for line in res["stdout"].splitlines():
                if line.startswith(nonce):
                    try:
                        info["result"] = json.loads(line[len(nonce):])
                    except json.JSONDecodeError:
                        info["error"] = "Ergebniszeile des Runners nicht lesbar"
            if info["result"] is None and not info["error"]:
                info["error"] = (
                    f"Kein Ergebnis aus der Sandbox (Exit-Code {res['returncode']}); "
                    f"stderr: {res['stderr'][-400:]}"
                )
            return info
        finally:
            info["duration_s"] = round(time.monotonic() - started, 2)
            shutil.rmtree(workdir, ignore_errors=True)

    def run_capability(self, code: str, input_text: str, params: dict) -> dict:
        return self._execute("run", {
            "capability.py": code,
            "input.txt": input_text,
            "params.json": json.dumps(params),
        }, [])

    def run_tests(self, code: str, tests_source: str, target: str = "capability") -> dict:
        files = {"capability.py": code, "tests.py": tests_source, **{
            f"{k}.py": v for k, v in STUBS.items()}}
        return self._execute("test", files, [target])

    def run_benchmark(self, code: str, bench_name: str, bench_source: str) -> dict:
        return self._execute("bench", {
            "capability.py": code, f"{bench_name}.py": bench_source}, [bench_name])
