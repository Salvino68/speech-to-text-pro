"""
Sandbox execution of model-generated capability code.

Generated code only ever runs here: inside bwrap (no network, own PID/IPC
namespace, read-only system dirs, fresh tmpfs, no home directory, no host
data) with kernel resource limits. There is no unsandboxed fallback — if bwrap
is missing, ``SandboxRequired`` propagates and the job is blocked.

Two processes run inside the sandbox. The trusted runner (``_RUNNER``)
executes tests/benchmarks and writes the nonce-tagged result. The capability
itself runs in a separate child process (``_CHILD``) and is reachable only
through a JSON pipe, so capability code cannot reach into the runner to forge
a test report — it can only influence its own return values. The nonce is
handed over in a file that is deleted before the child starts.
"""

import json
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time

from hermes_cap.registry.schema import BwrapPolicy, ResourceLimits
from hermes_cap.sandbox.bwrap_runner import BwrapRunner

PYTHON = "/usr/bin/python3"

SANDBOX_POLICY = BwrapPolicy(
    bind_ro=[], bind_rw=[], unshare_net=True, unshare_pid=True,
    unshare_ipc=True, new_session=True, die_with_parent=True,
)
SANDBOX_LIMITS = ResourceLimits(
    timeout_seconds=120, max_memory_mb=1024, max_output_bytes=2_000_000, max_cpu_seconds=60.0,
)

STUBS = {
    "stub_empty": "def run(input_text, params):\n    return {}\n",
    "stub_error": "def run(input_text, params):\n    return {\"error\": \"stub\"}\n",
}

_CHILD = r'''
# Untrusted side: imports the capability and answers run() requests over a pipe.
import importlib, io, json, os, sys
_out = os.fdopen(os.dup(1), "w", encoding="utf-8")
_null = os.open(os.devnull, os.O_WRONLY)
os.dup2(_null, 1)
os.dup2(_null, 2)
sys.stdout = io.StringIO()
sys.stderr = io.StringIO()
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _send(obj):
    _out.write(json.dumps(obj) + "\n")
    _out.flush()


try:
    _mod = importlib.import_module(sys.argv[1])
    _run = _mod.run
    _send({"ready": True})
except BaseException as exc:
    _send({"fatal": "%s: %s" % (type(exc).__name__, str(exc)[:500])})
    sys.exit(0)
for _line in sys.stdin:
    _req = json.loads(_line)
    try:
        _ret = _run(_req["t"], _req["p"])
        _send({"ret": _ret})
    except BaseException as exc:
        _send({"exc": "%s: %s" % (type(exc).__name__, str(exc)[:500])})
'''

_RUNNER = r'''
# Trusted side. The capability never runs in this interpreter: it lives in a
# child process and is reachable only through CapabilityProxy.run().
import io, json, os, select, signal, subprocess, sys, traceback

WORKDIR = os.path.dirname(os.path.abspath(__file__))
mode, args = sys.argv[1], sys.argv[2:]
with open(os.path.join(WORKDIR, ".nonce")) as _fh:
    nonce = _fh.read().strip()
os.remove(os.path.join(WORKDIR, ".nonce"))
sys.path.insert(0, WORKDIR)
_real_out = sys.stdout
sys.stdout = io.StringIO()
CALL_TIMEOUT = 20


def emit(obj):
    _real_out.write("\n" + nonce + json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    _real_out.flush()


class CapabilityError(Exception):
    pass


class CapabilityProxy:
    def __init__(self, module):
        self.module = module
        self.proc = None
        self._start()

    def _start(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-B", os.path.join(WORKDIR, "child.py"), self.module],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            close_fds=True, text=True, encoding="utf-8")
        first = self._read(CALL_TIMEOUT)
        if not first.get("ready"):
            raise CapabilityError("Modul nicht ladbar: " + str(first.get("fatal", first)))

    def _read(self, timeout):
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if not ready:
            self.proc.kill()
            raise CapabilityError("Zeitlimit (%d s) im Aufruf ueberschritten" % timeout)
        line = self.proc.stdout.readline()
        if not line:
            raise CapabilityError("Faehigkeitsprozess unerwartet beendet")
        try:
            msg = json.loads(line)
        except ValueError:
            raise CapabilityError("unlesbare Antwort des Faehigkeitsprozesses")
        if not isinstance(msg, dict):
            raise CapabilityError("unlesbare Antwort des Faehigkeitsprozesses")
        return msg

    def run(self, input_text, params):
        if self.proc.poll() is not None:
            self._start()
        try:
            self.proc.stdin.write(json.dumps({"t": input_text, "p": params}) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            raise CapabilityError("Faehigkeitsprozess nicht erreichbar")
        msg = self._read(CALL_TIMEOUT)
        if "exc" in msg:
            raise CapabilityError("run() loeste eine Ausnahme aus - " + str(msg["exc"]))
        if "ret" not in msg:
            raise CapabilityError("unvollstaendige Antwort des Faehigkeitsprozesses")
        return msg["ret"]

    def close(self):
        try:
            self.proc.kill()
        except Exception:
            pass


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


cap = None
try:
    if mode == "run":
        with open(os.path.join(WORKDIR, "input.txt"), encoding="utf-8") as fh:
            text = fh.read()
        with open(os.path.join(WORKDIR, "params.json"), encoding="utf-8") as fh:
            params = json.load(fh)
        cap = CapabilityProxy("capability")
        out = cap.run(text, params)
        if not isinstance(out, dict):
            emit({"ok": False, "error": "run() lieferte %s statt dict" % type(out).__name__})
        else:
            emit({"ok": True, "output": out})
    elif mode == "test":
        cap = CapabilityProxy(args[0])
        tests = _load("tests")
        kategorien = getattr(tests, "KATEGORIEN", {})
        if not isinstance(kategorien, dict):
            kategorien = {}
        results = []
        for name, fn in list(vars(tests).items()):
            if not name.startswith("test_") or not callable(fn):
                continue
            entry = {"name": name, "kategorie": str(kategorien.get(name, "unbekannt")),
                     "doc": (getattr(fn, "__doc__", "") or "").strip()[:300],
                     "passed": False, "detail": ""}
            try:
                signal.alarm(30)
                fn(cap.run)
                signal.alarm(0)
                entry["passed"] = True
            except _Timeout:
                entry["detail"] = "Zeitlimit (30 s) ueberschritten"
            except AssertionError as exc:
                signal.alarm(0)
                entry["detail"] = _short_tb(exc, "tests.py")
            except Exception as exc:
                signal.alarm(0)
                entry["detail"] = "Ausnahme - " + _short_tb(exc, "tests.py")
            results.append(entry)
        emit({"ok": True, "tests": results})
    elif mode == "bench":
        cap = CapabilityProxy("capability")
        bench = _load(args[0])
        signal.alarm(75)
        report = bench.evaluate(cap.run)
        signal.alarm(0)
        emit({"ok": True, "benchmark": report})
    else:
        emit({"ok": False, "error": "unbekannter Modus"})
except _Timeout:
    emit({"ok": False, "error": "Zeitlimit ueberschritten"})
except BaseException as exc:
    emit({"ok": False, "error": _short_tb(exc)})
finally:
    if cap is not None:
        cap.close()
'''


class SandboxExecutor:
    """Runs capability code, generated tests and trusted benchmarks in bwrap."""

    _slots = threading.BoundedSemaphore(2)   # at most two sandboxes at a time

    def __init__(self, runner: BwrapRunner = None):
        self._bwrap = runner or BwrapRunner()

    @staticmethod
    def available() -> bool:
        return BwrapRunner.is_available()

    def _execute(self, mode: str, files: dict, args: list) -> dict:
        with self._slots:
            return self._execute_locked(mode, files, args)

    def _execute_locked(self, mode: str, files: dict, args: list) -> dict:
        workdir = tempfile.mkdtemp(prefix="hermes_capdev_", dir="/tmp")
        nonce = secrets.token_hex(16)
        started = time.monotonic()
        info = {"sandbox": "bwrap", "network": "getrennt (unshare-net)", "mode": mode,
                "returncode": None, "duration_s": None, "error": None, "result": None,
                "stderr": ""}
        try:
            for name, content in {**files, "runner.py": _RUNNER, "child.py": _CHILD,
                                  ".nonce": nonce}.items():
                if os.sep in name or name.startswith("..") or not name.strip("."):
                    raise ValueError(f"unzulaessiger Dateiname {name!r}")
                with open(os.path.join(workdir, name), "w", encoding="utf-8") as fh:
                    fh.write(content)
            cmd = [PYTHON, "-I", "-B", os.path.join(workdir, "runner.py"), mode, *args]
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
