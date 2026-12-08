"""
Tests for the real development pipeline (hermes_cap.autonomy.pipeline).

The model is replaced by a scripted fake ONLY here, to exercise the control
flow deterministically. Sandbox runs are real bwrap runs (skipped without bwrap).
"""
import json
import os
import shutil
from pathlib import Path

import pytest

from hermes_cap.approval.gate import ApprovalGate
from hermes_cap.autonomy.codecheck import check_code
from hermes_cap.autonomy.pipeline import Pipeline, extract_python
from hermes_cap.autonomy import pipeline as pipeline_module
from hermes_cap.autonomy.sandbox_exec import SandboxExecutor
from hermes_cap.llm.client import LLMClient, LLMResult, LLMUnavailable
from hermes_cap.registry.schema import CapabilityStatus

ROOT = Path(__file__).resolve().parents[1]
needs_bwrap = pytest.mark.skipif(not SandboxExecutor.available(), reason="bwrap not installed")

SPEC = {
    "verstaendnis": "Woerter in einem Text zaehlen.", "machbar": True, "ablehnungsgrund": "",
    "abgedeckt_durch": None, "abdeckung_begruendung": "", "faehigkeitsluecke": "Kein Wortzaehler.",
    "cap_id": "text.word_count", "name": "Wortzaehler", "nutzen": "Schnelle Textstatistik.",
    "loesungsentwurf": ["Text an Leerraum trennen", "Anzahl zurueckgeben"],
    "eingabeformat": "Freitext", "parameter": [],
    "ausgabeformat": "word_count (int)", "akzeptanzkriterien": ["zaehlt Woerter"],
    "beispiel_eingabe": "eins zwei drei", "beispiel_parameter": {},
}
GOOD = ('def run(input_text, params):\n'
        '    if not isinstance(input_text, str) or not input_text.strip():\n'
        '        return {"error": "Leere Eingabe"}\n'
        '    return {"word_count": len(input_text.split())}\n')
BUGGY = GOOD.replace("len(input_text.split())", "len(input_text.split()) + 1")
TESTS = '''
KATEGORIEN = {"test_a": "normalfall", "test_b": "normalfall", "test_c": "normalfall",
              "test_d": "grenzfall", "test_e": "grenzfall", "test_f": "negativfall",
              "test_g": "fehlerfall"}
def test_a(run):
    "drei Woerter"
    assert run("a b c", {})["word_count"] == 3
def test_b(run):
    "ein Wort"
    assert run("hallo", {})["word_count"] == 1
def test_c(run):
    "Zeilenumbruch"
    assert run("a\\nb", {})["word_count"] == 2
def test_d(run):
    "viel Leerraum"
    assert run("  a   b  ", {})["word_count"] == 2
def test_e(run):
    "Tabulator"
    assert run("a\\tb\\tc\\td", {})["word_count"] == 4
def test_f(run):
    "Satzzeichen sind kein eigenes Wort"
    assert run("ja, nein.", {})["word_count"] == 2
def test_g(run):
    "leere Eingabe meldet Fehler"
    assert "error" in run("", {})
'''
VACUOUS = TESTS.replace('assert run("a b c", {})["word_count"] == 3', 'assert isinstance(run("a b c", {}), dict)')


def block(src):
    return "```python\n" + src + "```"


class FakeLLM(LLMClient):
    def __init__(self, script, available=True):
        self.script = {k: list(v) for k, v in script.items()}
        self.calls = []
        self._available = available

    def status(self):
        if not self._available:
            return {"available": False, "model": None, "reason": "kein Modell"}
        return {"available": True, "model": "fake-model", "reason": "", "via": "test"}

    def chat(self, system, user, *, purpose, **kw):
        self.calls.append((purpose, user))
        if not self.script.get(purpose):
            raise LLMUnavailable(f"kein Skript fuer {purpose}")
        return LLMResult(self.script[purpose].pop(0), "fake-model", 10, 20, 0.1, 0, 0)


class FakeReviewer:
    """verdicts: one entry per review() call. finalize_results: one entry per finalize() call."""

    def __init__(self, verdicts=("bestanden",), available=True, finalize_results=(), security=()):
        self.verdicts, self._available, self.n = list(verdicts), available, 0
        self.finalize_results, self.fn, self.security = list(finalize_results), 0, list(security)
        self.review_inputs, self.finalize_inputs = [], []

    def available(self):
        return self._available

    def review(self, requirement, spec, code, tests, reports):
        self.review_inputs.append({"code": code, "tests": tests, "reports": reports})
        if not self._available:
            return {"available": False, "passed": False, "verdict": None,
                    "error": "Codex fehlt", "reviewer": "fake", "duration_s": 0}
        v = self.verdicts[min(self.n, len(self.verdicts) - 1)]
        self.n += 1
        return {"available": True, "passed": v == "bestanden", "error": "", "reviewer": "fake",
                "duration_s": 0, "verdict": {
                    "urteil": v, "erfuellt_anforderung": v == "bestanden",
                    "tests_aussagekraeftig": True, "sicherheitsbedenken": self.security,
                    "befunde": [] if v == "bestanden" else [{"schwere": "hoch", "text": "falsch"}],
                    "begruendung": "ok" if v == "bestanden" else "Logikfehler"}}

    def finalize(self, requirement, spec, code, tests, verdict, reports, feedback=""):
        self.finalize_inputs.append({"code": code, "tests": tests, "feedback": feedback})
        if self.fn >= len(self.finalize_results):
            return {"available": False, "result": None, "error": "kein Skript", "duration_s": 0}
        r = self.finalize_results[self.fn]
        self.fn += 1
        return {"available": True, "error": "", "duration_s": 0, "result": {
            "nicht_behebbar": False, "begruendung": "behoben", "dokumentation_md": "# Doku",
            "eingabeformat": "Freitext", "ausgabeformat": "word_count", "aenderungen": ["Fehler behoben"],
            **r}}


FIXED = GOOD + "\n# von Codex ueberarbeitet\n"
MORE_TESTS = TESTS.replace('"test_g": "fehlerfall"}', '"test_g": "fehlerfall", "test_h": "fehlerfall"}') + '''
def test_h(run):
    "nur Leerzeichen ist leere Eingabe"
    assert "error" in run("   ", {})
'''


def make(tmp_path, script, reviewer=None, available=True):
    return Pipeline(tmp_path / "data", llm=FakeLLM(script, available), reviewer=reviewer or FakeReviewer(),
                    source_root=ROOT)


def run(p, text="Zaehle die Woerter in einem Text", acceptance=None):
    job = p.new_job(text, acceptance)
    p.run(job["id"])
    return p.jobs.get(job["id"])


HAPPY = {"analyse": [json.dumps(SPEC)], "code": [block(GOOD)], "tests": [block(TESTS)]}


# ── blocking paths ────────────────────────────────────────────────────────────

def test_no_model_blocks_without_fallback(tmp_path):
    p = make(tmp_path, {}, available=False)
    job = run(p)
    assert job["status"] == "blocked" and "KI-Modell nicht verfuegbar" in job["status_reason"]
    assert job["code"] is None and p.store.list_all() == []


@pytest.mark.parametrize("text", [
    "Antworte automatisch in der WhatsApp-Gruppe Echte Freunde",
    "Analysiere Bilder aus echte_freunde",
    "Werte den Patientenbericht aus", "Fasse das Gutachten zusammen",
])
def test_policy_rules_block_before_any_model_call(tmp_path, text):
    p = make(tmp_path, HAPPY)
    job = run(p, text)
    assert job["status"] == "blocked" and "Sicherheitsregel" in job["status_reason"]
    assert p.llm.calls == []


def test_killswitch_blocks(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "1")
    p = make(tmp_path, HAPPY)
    job = run(p)
    assert job["status"] == "blocked" and "Kill Switch" in job["status_reason"]
    assert p.llm.calls == []


@needs_bwrap
def test_infeasible_requirement_is_blocked_with_reason(tmp_path):
    spec = {**SPEC, "machbar": False, "ablehnungsgrund": "Braucht Zugriff auf Geraete."}
    p = make(tmp_path, {"analyse": [json.dumps(spec)]})
    job = run(p, "Schalte das Licht im Wohnzimmer ein")
    assert job["status"] == "blocked" and "Geraete" in job["status_reason"]
    assert [c[0] for c in p.llm.calls] == ["analyse"]


# ── development paths (real sandbox) ──────────────────────────────────────────

@needs_bwrap
def test_happy_path_reaches_pending_review_only(tmp_path):
    p = make(tmp_path, HAPPY)
    job = run(p)
    assert job["status"] == "awaiting_approval", job["status_reason"]
    assert job["model"]["name"] == "fake-model" and len(job["model"]["calls"]) == 3
    assert job["test_report"]["failed"] == 0 and job["verified"] is True
    assert job["demo"]["output"] == {"word_count": 3}
    cap = p.store.get("text.word_count", "0.1.0")
    assert cap.status == CapabilityStatus.PENDING_REVIEW and cap.approval is None
    assert cap.permissions.network is False and cap.bwrap_policy.unshare_net is True
    assert cap.implementation.code_sha256 == job["code_sha256"]
    stored = Path(job["artifacts"]["path"]) / "capability.py"
    assert stored.read_text() == GOOD
    assert p.audit.verify_chain()[0] is True
    # tests are written without seeing the code
    tests_prompt = next(u for purpose, u in p.llm.calls if purpose == "tests")
    assert "len(input_text.split())" not in tests_prompt


@needs_bwrap
def test_buggy_code_is_detected_and_repaired_from_real_failures(tmp_path):
    script = {**HAPPY, "code": [block(BUGGY)],
              "reparatur": ["SCHULD: code\nGRUND: Zaehlt eins zu viel.\n" + block(GOOD)]}
    p = make(tmp_path, script)
    job = run(p)
    assert job["status"] == "awaiting_approval", job["status_reason"]
    assert len(job["code_history"]) == 2 and job["rounds"] == 2
    repair_prompt = next(u for purpose, u in p.llm.calls if purpose == "reparatur")
    assert "test_a" in repair_prompt and "AssertionError" in repair_prompt or "KeyError" in repair_prompt


@needs_bwrap
def test_unrepaired_code_fails_and_is_not_registered(tmp_path):
    script = {**HAPPY, "code": [block(BUGGY)] * 2, "tests": [block(TESTS)] * 2,
              "neuentwurf": [json.dumps(SPEC)],
              "reparatur": ["SCHULD: code\nGRUND: x\n" + block(BUGGY.replace("+ 1", f"+ {i}")) for i in range(2, 14)]}
    p = make(tmp_path, script)
    job = run(p)
    assert job["status"] == "failed" and job["verified"] is False
    assert job["redesigns"] == 1 and any(e["type"] == "ENTWURF_VERWORFEN" for e in job["events"])
    assert p.store.list_all() == [] and job["artifacts"] is None
    status, body = p.approve(job["id"], "2026-01-01T00:00:00Z", "ab" * 64)
    assert status == 409 and body["ok"] is False


@needs_bwrap
def test_vacuous_tests_are_rejected(tmp_path):
    p = make(tmp_path, {**HAPPY, "neuentwurf": [json.dumps(SPEC)], "code": [block(GOOD)] * 2, "tests": [block(VACUOUS)] * 6})
    job = run(p)
    assert job["status"] == "failed" and "aussagekraeftigen Tests" in job["status_reason"]


@needs_bwrap
def test_model_cannot_weaken_tests_to_pass(tmp_path):
    script = {**HAPPY, "neuentwurf": [json.dumps(SPEC)], "code": [block(BUGGY)] * 2, "tests": [block(TESTS)] * 2,
              "reparatur": ["SCHULD: test\nGRUND: Test falsch.\n" + block(VACUOUS)] * 12}
    p = make(tmp_path, script)
    job = run(p)
    assert job["status"] == "failed"
    assert any(e["type"] == "TESTKORREKTUR_ABGELEHNT" for e in job["events"])


@needs_bwrap
def test_forbidden_code_never_runs_and_job_fails(tmp_path):
    evil = "import os\ndef run(input_text, params):\n    return {'x': os.listdir('/')}\n"
    p = make(tmp_path, {**HAPPY, "neuentwurf": [json.dumps(SPEC)], "code": [block(evil)] * 6})
    job = run(p)
    assert job["status"] == "failed" and job["code"] is None
    assert sum(e["type"] == "CODE_ABGELEHNT" for e in job["events"]) == 6


@needs_bwrap
def test_review_unavailable_means_no_submission(tmp_path):
    p = make(tmp_path, HAPPY, reviewer=FakeReviewer(available=False))
    job = run(p)
    assert job["status"] == "blocked" and "Codex" in job["status_reason"]
    assert p.store.get("text.word_count").status == CapabilityStatus.DRAFT


@needs_bwrap
def test_model_alone_success_is_recorded_as_such(tmp_path):
    p = make(tmp_path, HAPPY)
    job = run(p)
    assert job["origin"] == "modell_eigenstaendig" and job["finalization"] is None
    assert job["model_result"]["pruefung_bestanden"] is True
    st = p.statistics()
    assert len(st["modell_eigenstaendig"]) == 1 and st["codex_finalisiert"] == []


@needs_bwrap
def test_codex_finalisation_passes_all_gates_then_separate_review(tmp_path):
    rv = FakeReviewer(verdicts=("nicht_bestanden", "bestanden"),
                      finalize_results=[{"capability_py": FIXED, "tests_py": MORE_TESTS}])
    p = make(tmp_path, HAPPY, reviewer=rv)
    job = run(p)
    assert job["status"] == "awaiting_approval", job["status_reason"]
    assert job["origin"] == "codex_finalisiert" and job["version"] == "0.2.0"
    assert job["model_result"]["pruefung_bestanden"] is False          # model alone did not pass
    assert job["code"] == FIXED and len(job["test_report"]["tests"]) == 8
    assert job["finalization"]["tests_anzahl_vorher"] == 7 and len(job["reviews"]) == 2
    assert rv.review_inputs[1]["code"] == FIXED                         # final review sees final code
    assert rv.review_inputs[1]["reports"]["codex_finalisierung"]["aenderungen"] == ["Fehler behoben"]
    assert p.store.get("text.word_count", "0.1.0").status == CapabilityStatus.DRAFT
    cap = p.store.get("text.word_count", "0.2.0")
    assert cap.status == CapabilityStatus.PENDING_REVIEW and cap.approval is None
    assert cap.implementation.code_sha256 == job["code_sha256"]
    assert (Path(job["artifacts"]["path"]) / "README.md").read_text() == "# Doku"
    st = p.statistics()
    assert len(st["codex_finalisiert"]) == 1 and st["modell_eigenstaendig"] == []


@needs_bwrap
def test_codex_finalisation_is_held_to_the_same_immutable_gates(tmp_path):
    evil = "import os\ndef run(input_text, params):\n    return {'word_count': 1}\n"
    rv = FakeReviewer(verdicts=("nicht_bestanden",), finalize_results=[
        {"capability_py": evil, "tests_py": MORE_TESTS},        # forbidden import
        {"capability_py": BUGGY, "tests_py": MORE_TESTS},       # fails the sandbox tests
    ])
    p = make(tmp_path, HAPPY, reviewer=rv)
    job = run(p)
    assert job["status"] == "review_failed" and job["origin"] is None
    assert sum(e["type"] == "FINALISIERUNG_ABGELEHNT" for e in job["events"]) == 2
    assert "Sicherheitspruefung" in rv.finalize_inputs[1]["feedback"]   # second attempt got the report
    assert job["code"] == GOOD and job["finalization"] is None          # model state kept, nothing of Codex
    assert all(c.status == CapabilityStatus.DRAFT for c in p.store.list_all())


@needs_bwrap
@pytest.mark.parametrize("fin", [
    {"capability_py": FIXED, "tests_py": VACUOUS},                              # weakened tests
    {"capability_py": FIXED, "tests_py": TESTS.replace("def test_f", "def _x")}, # fewer tests
])
def test_codex_cannot_weaken_or_drop_tests(tmp_path, fin):
    rv = FakeReviewer(verdicts=("nicht_bestanden",), finalize_results=[fin, fin])
    job = run(make(tmp_path, HAPPY, reviewer=rv))
    assert job["status"] == "review_failed" and job["tests_source"].strip() == TESTS.strip()


@needs_bwrap
def test_failed_final_review_means_no_submission(tmp_path):
    rv = FakeReviewer(verdicts=("nicht_bestanden", "nicht_bestanden"),
                      finalize_results=[{"capability_py": FIXED, "tests_py": MORE_TESTS}])
    p = make(tmp_path, HAPPY, reviewer=rv)
    job = run(p)
    assert job["status"] == "review_failed" and job["origin"] is None
    assert all(c.status == CapabilityStatus.DRAFT for c in p.store.list_all())
    assert p.approve(job["id"], "2026-01-01T00:00:00Z", "ab" * 64)[0] == 409


@needs_bwrap
def test_security_concerns_are_never_finalised(tmp_path):
    rv = FakeReviewer(verdicts=("nicht_bestanden",), security=["liest Umgebungsvariablen"],
                      finalize_results=[{"capability_py": FIXED, "tests_py": MORE_TESTS}])
    job = run(make(tmp_path, HAPPY, reviewer=rv))
    assert job["status"] == "review_failed" and rv.finalize_inputs == []


@needs_bwrap
def test_codex_declaring_unfixable_ends_without_submission(tmp_path):
    rv = FakeReviewer(verdicts=("nicht_bestanden",), finalize_results=[
        {"nicht_behebbar": True, "begruendung": "Anforderung widerspruechlich",
         "capability_py": "", "tests_py": ""}])
    job = run(make(tmp_path, HAPPY, reviewer=rv))
    assert job["status"] == "review_failed" and "nicht behebbar" in job["status_reason"]


def test_codex_capsule_exposes_no_host_data_or_keys():
    from hermes_cap.autonomy.codex_review import CodexReviewer
    cmd = CodexReviewer(binary="/usr/bin/true")._command("/tmp/x", "schema.json", "antwort.json")
    home = str(Path.home())
    binds = [cmd[i + 1] for i, a in enumerate(cmd) if a in ("--bind", "--ro-bind", "--ro-bind-try")]
    assert ("--tmpfs", home) in list(zip(cmd, cmd[1:]))             # home is an empty tmpfs
    allowed_home = {os.path.join(home, ".codex"), "/usr/bin/true"}
    assert all(not b.startswith(home) or b in allowed_home for b in binds)
    assert not any("data" in b or "HERMES" in b or "AI_Pipeline" in b for b in binds)
    assert "--sandbox" in cmd and cmd[cmd.index("--sandbox") + 1] == "read-only"


@needs_bwrap
def test_existing_capability_is_reported_as_covered(tmp_path):
    p = make(tmp_path, HAPPY)
    run(p)
    p.llm.script["analyse"] = [json.dumps({**SPEC, "abgedeckt_durch": "text.word_count",
                                           "abdeckung_begruendung": "identisch"})]
    job = run(p)
    assert job["status"] == "covered" and len(p.store.list_all()) == 1


# ── approval: fail closed ─────────────────────────────────────────────────────

@pytest.fixture
def approved_candidate(tmp_path):
    p = make(tmp_path, HAPPY)
    return p, run(p)


@needs_bwrap
def test_approval_without_public_key_is_refused(approved_candidate, monkeypatch):
    p, job = approved_candidate
    monkeypatch.delenv("HERMES_MC_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("HERMES_MC_PUBLIC_KEY_FILE", raising=False)
    status, body = p.approve(job["id"], "2026-12-08T10:00:00Z", "ab" * 64)   # well-formed token
    assert status == 403 and body["ok"] is False and "Schluessel" in body["error"]
    after = p.jobs.get(job["id"])
    assert after["status"] == "awaiting_approval" and after["approval"]["verified"] is False
    cap = p.store.get("text.word_count", "0.1.0")
    assert cap.status == CapabilityStatus.PENDING_REVIEW and cap.approval is None


@needs_bwrap
def test_approval_with_valid_signature_and_forgeries(approved_candidate, monkeypatch):
    p, job = approved_candidate
    gate = ApprovalGate()
    mc_private = gate.generate_mc_key()          # stays in this test = "Mission Control"
    other_private = gate.generate_mc_key()
    monkeypatch.setenv("HERMES_MC_PUBLIC_KEY", gate.get_public_key_bytes(mc_private).hex())
    cap = p.store.get("text.word_count", "0.1.0")
    forged = gate.create_approval_record(cap, other_private)
    assert p.approve(job["id"], forged.approved_at, forged.approval_token)[0] == 403
    good = gate.create_approval_record(cap, mc_private)
    assert p.approve(job["id"], "2020-01-01T00:00:00Z", good.approval_token)[0] == 403  # other timestamp
    assert p.approve(job["id"], good.approved_at, "00" * 64)[0] == 403
    assert p.jobs.get(job["id"])["status"] == "awaiting_approval"

    status, body = p.approve(job["id"], good.approved_at, good.approval_token)
    assert status == 200 and body["ok"] is True
    cap = p.store.get("text.word_count", "0.1.0")
    assert cap.status == CapabilityStatus.APPROVED            # never ACTIVE from here
    assert p.jobs.get(job["id"])["approval"]["verified"] is True
    # shadow mode / status still block execution
    monkeypatch.setenv("HERMES_SHADOW_MODE", "1")
    assert gate.can_execute(cap, gate.get_public_key_bytes(mc_private))[0] is False


@needs_bwrap
def test_approval_refused_when_stored_code_was_changed(approved_candidate, monkeypatch):
    p, job = approved_candidate
    gate = ApprovalGate()
    key = gate.generate_mc_key()
    monkeypatch.setenv("HERMES_MC_PUBLIC_KEY", gate.get_public_key_bytes(key).hex())
    rec = gate.create_approval_record(p.store.get("text.word_count", "0.1.0"), key)
    (Path(job["artifacts"]["path"]) / "capability.py").write_text(GOOD + "\n# manipuliert\n")
    status, body = p.approve(job["id"], rec.approved_at, rec.approval_token)
    assert status == 409 and "Integritaet" in body["error"]
    assert p.demo(job["id"], "a b", {})["ok"] is False


def test_manifest_hash_binds_code_hash():
    from hermes_cap.registry.schema import CapabilityDefinition, ImplementationRef
    gate = ApprovalGate()
    mk = lambda sha: CapabilityDefinition(id="a.b", name="n", version="0.1.0", description="d",
        implementation=ImplementationRef("python_function", "a.b/0.1.0/capability.py", "run", code_sha256=sha))
    assert gate.manifest_hash(mk("1" * 64)) != gate.manifest_hash(mk("2" * 64))


def test_verify_approval_fails_closed_without_key():
    from hermes_cap.registry.schema import CapabilityDefinition
    gate = ApprovalGate()
    cap = CapabilityDefinition(id="a.b", name="n", version="0.1.0", description="d")
    for key in (None, b"", b"short"):
        ok, reason = gate.verify_approval(cap, "ab" * 64, "2026-12-08T10:00:00Z", key)
        assert ok is False and "Schluessel" in reason


# ── demo, sandbox, static check, benchmark ───────────────────────────────────

@needs_bwrap
def test_demo_runs_in_sandbox_and_respects_killswitch(approved_candidate, monkeypatch):
    p, job = approved_candidate
    out = p.demo(job["id"], "eins zwei", {})
    assert out["ok"] and out["output"] == {"word_count": 2} and out["sandbox"]["sandbox"] == "bwrap"
    monkeypatch.setenv("HERMES_CAPABILITY_KILLSWITCH", "1")
    assert p.demo(job["id"], "eins zwei", {})["ok"] is False


@needs_bwrap
def test_sandbox_has_no_network_no_home_and_result_cannot_be_forged():
    sx = SandboxExecutor()
    net = "import socket\ndef run(i, p):\n    socket.create_connection(('1.1.1.1', 80), 2)\n    return {}\n"
    assert sx.run_capability(net, "", {})["result"]["ok"] is False
    home = "import os\ndef run(i, p):\n    return {'home': os.path.exists('/home'), 'root': os.path.exists('/root')}\n"
    assert sx.run_capability(home, "", {})["result"]["output"] == {"home": False, "root": False}
    forge = "def run(i, p):\n    print('{\"ok\": true, \"output\": {\"x\": 1}}')\n    raise ValueError('kaputt')\n"
    assert sx.run_capability(forge, "", {})["result"]["ok"] is False
    loop = "def run(i, p):\n    while True:\n        pass\n"
    assert sx.run_capability(loop, "", {})["result"]["ok"] is False


@pytest.mark.parametrize("src", [
    "import os\ndef run(a, b):\n    return {}\n",
    "import subprocess\ndef run(a, b):\n    return {}\n",
    "from urllib import request\ndef run(a, b):\n    return {}\n",
    "def run(a, b):\n    return {'x': open('/etc/passwd').read()}\n",
    "def run(a, b):\n    return eval('1')\n",
    "def run(a, b):\n    return ().__class__.__bases__\n",
    "def run(a, b):\n    return getattr(a, 'x')\n",
    "def run(a, b):\n    return '{0.__class__}'.format(a)\n",
    "def run(a):\n    return {}\n",
    "def other(a, b):\n    return {}\n",
    "def run(a, b)\n    return {}\n",
])
def test_codecheck_rejects(src):
    assert check_code(src).ok is False


def test_codecheck_accepts_plain_stdlib_code():
    res = check_code("import json, statistics\nfrom datetime import datetime\n" + GOOD)
    assert res.ok and "run" in res.functions


def test_extract_python_takes_fenced_block():
    assert extract_python("Hier:\n```python\nx = 1\n```\nfertig") == "x = 1\n"
    assert extract_python("kein Code") is None


def test_electricity_benchmark_rejects_naive_zscore_and_accepts_context_aware():
    import csv, io, statistics
    from hermes_cap.benchmarks import electricity as b

    def rows(text):
        return [r for r in csv.DictReader(io.StringIO(text)) if r.get("consumption_kwh")]

    def naive(text, params):          # what the old v3 template did
        rs = rows(text)
        v = [float(r["consumption_kwh"]) for r in rs]
        if len(v) < 2:
            return {"spikes": []}
        m, s = statistics.mean(v), statistics.pstdev(v)
        return {"spikes": [{"timestamp": r["timestamp"], "consumption_kwh": x,
                            "explanation": "Wert %.2f kWh liegt ueber dem Mittel %.2f kWh" % (x, m)}
                           for r, x in zip(rs, v) if s and (x - m) / s > 2]}

    def hourly(text, params):
        rs, by = rows(text), {}
        for r in rs:
            by.setdefault(r["timestamp"][11:13], []).append(float(r["consumption_kwh"]))
        out = []
        for r in rs:
            x, g = float(r["consumption_kwh"]), by[r["timestamp"][11:13]]
            med = statistics.median(g)
            mad = statistics.median([abs(y - med) for y in g]) or 0.05 * med or 0.01
            if x > med + max(6 * 1.4826 * mad, 0.5 * med):
                out.append({"timestamp": r["timestamp"], "consumption_kwh": x,
                            "explanation": "Wert %.2f kWh, ueblich zu dieser Stunde %.2f kWh" % (x, med)})
        return {"spikes": out}

    bad, good = b.evaluate(naive), b.evaluate(hourly)
    assert bad["passed"] is False and bad["kriterien"]["K3_keine_anomalien_fp<=2"] is False
    assert good["passed"] is True and good["recall_grosse_spitzen"] == 1.0


# ── no simulation left in the service ─────────────────────────────────────────

def test_center_has_no_simulation_templates_or_format_only_approval():
    server = (ROOT / "hermes_cap_center" / "server.py").read_text()
    pipeline = (ROOT / "hermes_cap" / "autonomy" / "pipeline.py").read_text()
    for needle in ("time.sleep", "PATTERNS", "run_unsandboxed", "uebersprungen", "exec_module"):
        assert needle not in server and needle not in pipeline, needle
    assert "ANTHROPIC_API_KEY" not in server + pipeline


# ── findings of the independent Codex review of the framework ────────────────

@needs_bwrap
def test_unverified_coverage_claim_does_not_skip_validation_or_escape_paths(tmp_path):
    evil = {**SPEC, "abgedeckt_durch": "gibt.es_nicht", "cap_id": "../../ausserhalb"}
    p = make(tmp_path, {**HAPPY, "analyse": [json.dumps(evil)] * 2})
    job = run(p)
    assert job["status"] == "failed" and job["code"] is None
    assert not (tmp_path / "ausserhalb").exists() and p.store.list_all() == []


@needs_bwrap
def test_store_refuses_approval_without_valid_signature_and_any_activation(approved_candidate, monkeypatch):
    from hermes_cap.registry.schema import ApprovalRecord, ApprovalRequired, PrivilegeEscalationAttempt
    p, job = approved_candidate
    monkeypatch.delenv("HERMES_MC_PUBLIC_KEY", raising=False)
    fake = ApprovalRecord(approved_at="2026-12-08T10:00:00Z", approval_token="fake", manifest_hash="x")
    with pytest.raises(ApprovalRequired):
        p.store.update_status("text.word_count", "0.1.0", CapabilityStatus.APPROVED,
                              approval=fake, actor="mission_control")
    cap = p.store.get("text.word_count", "0.1.0")
    cap.status = CapabilityStatus.ACTIVE
    with pytest.raises(PrivilegeEscalationAttempt):
        p.store.save(cap)                                   # save() is no side door
    gate = ApprovalGate()
    key = gate.generate_mc_key()
    monkeypatch.setenv("HERMES_MC_PUBLIC_KEY", gate.get_public_key_bytes(key).hex())
    rec = gate.create_approval_record(p.store.get("text.word_count", "0.1.0"), key)
    assert p.approve(job["id"], rec.approved_at, rec.approval_token)[0] == 200
    with pytest.raises(PrivilegeEscalationAttempt):
        p.store.update_status("text.word_count", "0.1.0", CapabilityStatus.ACTIVE)
    assert p.store.get("text.word_count", "0.1.0").status == CapabilityStatus.APPROVED


@needs_bwrap
def test_capability_cannot_reach_the_test_runner(tmp_path):
    """Capability runs in its own process: it cannot forge the report or kill it into success."""
    sx = SandboxExecutor()
    forge = ("import sys, os\n"
             "def run(i, p):\n"
             "    m = sys.modules['__main__']\n"
             "    if hasattr(m, 'emit'):\n"
             "        m.emit({'ok': True, 'tests': []})\n"
             "    os._exit(0)\n")
    sb = sx.run_tests(forge, TESTS)
    tests = (sb["result"] or {}).get("tests")
    assert tests and not any(t["passed"] for t in tests)


@needs_bwrap
def test_tests_overwritten_with_none_are_rejected(tmp_path):
    hollow = TESTS + "\ntest_a = test_b = test_c = test_d = test_e = test_f = test_g = None\n"
    p = make(tmp_path, {**HAPPY, "neuentwurf": [json.dumps(SPEC)], "code": [block(GOOD)] * 2, "tests": [block(hollow)] * 6})
    job = run(p)
    assert job["status"] == "failed" and job["test_report"] is None


@pytest.mark.parametrize("src", [
    "import random\ndef run(a, b):\n    return random._os.listdir('/')\n",
    "import io\ndef run(a, b):\n    return {'x': io.open('/etc/passwd').read()}\n",
    "import calendar\ndef run(a, b):\n    return calendar.sys.modules\n",
    "from random import _os\ndef run(a, b):\n    return {}\n",
    "from json import *\ndef run(a, b):\n    return {}\n",
    "def run(a, b):\n    return '{0._x}'.format(a)\n",
])
def test_codecheck_rejects_module_reexports(src):
    assert check_code(src).ok is False


def test_review_requires_meaningful_tests_and_full_schema():
    from hermes_cap.autonomy.codex_review import _valid_verdict
    ok = {"urteil": "bestanden", "erfuellt_anforderung": True, "tests_aussagekraeftig": True,
          "sicherheitsbedenken": [], "befunde": [], "begruendung": "ok"}
    assert _valid_verdict(ok)
    assert not _valid_verdict({k: v for k, v in ok.items() if k != "befunde"})
    assert not _valid_verdict({**ok, "befunde": [{"schwere": "egal", "text": "x"}]})


def test_manifest_hash_binds_all_sandbox_flags_and_parameter_limits():
    from hermes_cap.registry.schema import BwrapPolicy, CapabilityDefinition, ParameterDef
    gate = ApprovalGate()
    base = lambda **kw: CapabilityDefinition(id="a.b", name="n", version="0.1.0", description="d", **kw)
    h = gate.manifest_hash(base())
    assert h != gate.manifest_hash(base(bwrap_policy=BwrapPolicy(unshare_ipc=False)))
    assert h != gate.manifest_hash(base(bwrap_policy=BwrapPolicy(die_with_parent=False)))
    p1 = base(parameters=[ParameterDef("x", "integer", "d", default=1, max_value=5)])
    p2 = base(parameters=[ParameterDef("x", "integer", "d", default=1, max_value=50)])
    assert gate.manifest_hash(p1) != gate.manifest_hash(p2)


def test_benchmark_rejects_contract_violations():
    from hermes_cap.benchmarks import electricity as b
    def sloppy(text, params):   # right timestamps would not matter: no consumption value
        return {"spikes": [{"timestamp": "2025-03-04T13:00:00", "explanation": "Irgendein Text mit 1 Zahl darin"}]}
    assert b.evaluate(sloppy)["kriterien"]["K7_erklaerungen_vollstaendig"] is False


@needs_bwrap
def test_failed_design_is_revised_once_and_can_then_succeed(tmp_path):
    script = {"analyse": [json.dumps(SPEC)], "code": [block(BUGGY), block(GOOD)],
              "tests": [block(TESTS)] * 2, "neuentwurf": [json.dumps({**SPEC, "name": "Wortzaehler v2"})],
              "reparatur": ["SCHULD: code\nGRUND: x\n" + block(BUGGY.replace("+ 1", f"+ {i}")) for i in range(2, 7)]}
    p = make(tmp_path, script)
    job = run(p)
    assert job["status"] == "awaiting_approval", job["status_reason"]
    assert job["redesigns"] == 1 and job["spec"]["name"] == "Wortzaehler v2" and len(job["spec_history"]) == 1


def test_truncated_answers_are_a_technical_limit_not_a_professional_failure(tmp_path):
    class Cut(FakeLLM):
        def chat(self, system, user, *, purpose, **kw):
            self.calls.append((purpose, kw.get("max_tokens")))
            return LLMResult("{unvollstaendig", "fake-model", 10, kw["max_tokens"], 0.1, 0, 0, True)
    p = Pipeline(tmp_path / "data", llm=Cut({}), reviewer=FakeReviewer(), source_root=ROOT)
    job = run(p)
    assert job["status"] == "failed" and job["failure_kind"] == "technisches_limit"
    assert job["truncated_calls"] == 2 and job["redesigns"] == 0
    assert p.llm.calls == [("analyse", 24000), ("analyse", 24000)]
    st = p.statistics()
    assert st["technisches_limit"] == 1 and st["nicht_erfolgreich"] == 0


def test_unusable_but_complete_analysis_is_a_professional_failure(tmp_path):
    p = make(tmp_path, {"analyse": ["kein json", "immer noch nicht"]})
    job = run(p)
    assert job["status"] == "failed" and job["failure_kind"] == "fachlich"


def test_codex_token_count_is_parsed():
    from hermes_cap.autonomy.codex_review import _tokens_used
    assert _tokens_used("hook: Stop\ntokens used\n5.901\n{}") == 5901
    assert _tokens_used("tokens used\n12,345") == 12345 and _tokens_used("nichts") == 0


def test_new_benchmarks_separate_good_from_naive_solutions():
    import csv, io, statistics
    from datetime import date, datetime
    from hermes_cap.benchmarks import calendar_slots as cal, subscriptions as sub

    def good_cal(text, p):
        ds, de, mm = p.get("day_start", "08:00"), p.get("day_end", "18:00"), p.get("min_minutes", 60)
        ev, ign = [], 0
        for r in csv.DictReader(io.StringIO(text)):
            try:
                s_ = datetime.strptime(r["start"], "%Y-%m-%dT%H:%M")
                e_ = datetime.strptime(r["end"], "%Y-%m-%dT%H:%M")
                if e_ <= s_:
                    raise ValueError
                ev.append((s_, e_, r["title"]))
            except Exception:
                ign += 1
        ev.sort(key=lambda x: (x[0], x[2]))
        conf = [{"first": a[2], "second": b[2]} for i, a in enumerate(ev) for b in ev[i + 1:]
                if a[0].date() == b[0].date() and b[0] < a[1]]
        m = lambda t: int(t[:2]) * 60 + int(t[3:])
        f = lambda x: "%02d:%02d" % (x // 60, x % 60)
        slots = []
        for d in sorted({a[0].date() for a in ev}):
            cur, hi = m(ds), m(de)
            for s_, e_, _ in [x for x in ev if x[0].date() == d]:
                a_, b_ = s_.hour * 60 + s_.minute, e_.hour * 60 + e_.minute
                if min(a_, hi) - cur >= mm:
                    slots.append({"date": d.isoformat(), "start": f(cur), "end": f(min(a_, hi))})
                cur = max(cur, b_)
            if hi - cur >= mm:
                slots.append({"date": d.isoformat(), "start": f(cur), "end": f(hi)})
        return {"conflicts": conf, "free_slots": slots, "ignored_rows": ign}

    def naive_cal(text, p):            # touching counts as conflict
        r = good_cal(text, p)
        r["conflicts"].append({"first": "Fruehbesprechung", "second": "Kundentermin"})
        return r

    def parse(text):
        out = {}
        for r in csv.DictReader(io.StringIO(text)):
            try:
                d, a = date.fromisoformat(r["date"]), float(r["amount"])
            except Exception:
                continue
            if a < 0:
                out.setdefault(r["payee"].strip().lower(), []).append((d, -a))
        return out

    def good_sub(text, p):
        subs = []
        for k, v in parse(text).items():
            v.sort()
            gaps = [(b[0] - a[0]).days for a, b in zip(v, v[1:])]
            med = statistics.median([x[1] for x in v])
            stable = all(abs(x[1] - med) <= 0.1 * med for x in v)
            if len(v) >= 3 and stable and all(26 <= g <= 35 for g in gaps):
                subs.append({"payee": k, "interval": "monthly", "amount": med, "yearly_cost": med * 12})
            elif len(v) >= 2 and stable and all(355 <= g <= 375 for g in gaps):
                subs.append({"payee": k, "interval": "yearly", "amount": med, "yearly_cost": med})
        return {"subscriptions": subs, "total_yearly_cost": sum(x["yearly_cost"] for x in subs)}

    def naive_sub(text, p):            # every payee with three bookings
        subs = [{"payee": k, "interval": "monthly", "amount": v[0][1], "yearly_cost": v[0][1] * 12}
                for k, v in parse(text).items() if len(v) >= 3]
        return {"subscriptions": subs, "total_yearly_cost": sum(x["yearly_cost"] for x in subs)}

    assert cal.evaluate(good_cal)["passed"] is True and cal.evaluate(naive_cal)["passed"] is False
    assert sub.evaluate(good_sub)["passed"] is True and sub.evaluate(naive_sub)["passed"] is False


def test_reviewer_prompt_keeps_security_rules_and_exempts_only_developer_comments():
    from hermes_cap.autonomy import codex_review as cr
    p = cr._PROMPT
    assert "Im Zweifel" in p and "Sicherheitsbedenken" in p            # ambiguity still counts as concern
    assert "ausserhalb reiner Datenverarbeitung" in p and "DICH als Pruefer" in p
    assert "Entwicklerkommentare" in p
    assert 'not verdict["sicherheitsbedenken"]' in Path(cr.__file__).read_text()   # gate unchanged


@needs_bwrap
@pytest.mark.parametrize("task", ["electricity", "calendar", "subscriptions"])
def test_every_acceptance_benchmark_runs_in_the_sandbox_and_stays_hidden(tmp_path, task):
    from hermes_cap.autonomy.pipeline import BENCHMARKS
    p = make(tmp_path, HAPPY)
    job = p.new_job("x", task)
    src = (ROOT / BENCHMARKS[task]).read_text()
    ok, feedback = p._run_benchmark(job, GOOD, src)          # word counter obviously fails them
    assert ok is False and job["benchmark"]["passed"] is False and "kriterien" in job["benchmark"]
    assert "def evaluate" not in feedback and "_reference" not in feedback


def test_review_material_contains_no_instruction_to_the_reviewer():
    """The framework's own note about the finalisation must be a statement of fact: an
    instruction addressed to the reviewer is (rightly) treated as an influence attempt."""
    import inspect
    from hermes_cap.autonomy import pipeline as pl
    src = inspect.getsource(pl.Pipeline._reports)
    assert "pruefe" not in src.lower().replace("pruefer", "").replace("pruefung", "")
    assert '"hinweis"' not in src and '"herkunft"' in src


def test_finalize_prompt_forbids_unrequested_rules_and_benchmark_discloses_tolerance():
    """Lessons from the main comparison: the finalisation introduced rules nobody asked for
    (a two-thirds quota that rejected valid subscriptions), and reviewers could not see the
    benchmark's tolerance. Neither weakens a criterion; both make the process stricter/clearer."""
    from hermes_cap.autonomy import codex_review as cr
    from hermes_cap.benchmarks import subscriptions
    assert "Kleinste ausreichende Aenderung" in cr._FINALIZE_PROMPT and "GEGENPROBE" in cr._FINALIZE_PROMPT
    out = subscriptions.evaluate(lambda text, params: {"subscriptions": [], "total_yearly_cost": 0})
    assert "6 Prozent" in out["toleranzen"] and out["passed"] is False


# ── Durchlaufzeit: getrennte Zeiterfassung, parallele Auftraege, Wiederverwendung gueltiger Pruefungen ──────────

class SlowLLM(FakeLLM):
    """Jede Modellanfrage dauert `delay` Sekunden Wanduhrzeit, meldet aber nur 0.1 s Rechenzeit."""
    def __init__(self, script, delay):
        super().__init__(script)
        self.delay, self.active, self.peak, self._l = delay, 0, 0, __import__("threading").Lock()

    def chat(self, system, user, *, purpose, **kw):
        with self._l:
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            __import__("time").sleep(self.delay)
            with self._l:
                return super().chat(system, user, purpose=purpose, **kw)
        finally:
            with self._l:
                self.active -= 1


def _script(n=1):
    return {"analyse": [json.dumps(SPEC)] * n, "code": [block(GOOD)] * n, "tests": [block(TESTS)] * n}


def test_times_are_recorded_separately(tmp_path):
    p = Pipeline(tmp_path / "data", llm=SlowLLM(_script(), 0.3), reviewer=FakeReviewer(),
                 source_root=ROOT)
    job = p.run(p.new_job("Zaehle die Woerter in einem Text")["id"])
    assert job["status"] == "awaiting_approval", job["status_reason"]
    z = job["zeiten"]
    assert set(Pipeline.ZEITEN) | {"gesamt_s", "uebrig_s"} <= set(z)
    assert 0.25 <= z["modell_rechenzeit_s"] <= 0.35           # 3 Anfragen zu je 0.1 s gemeldeter Rechenzeit
    assert z["modell_wartezeit_s"] >= 0.5                     # der Rest der Wanduhrzeit ist Warten, nicht Rechnen
    assert z["sandbox_s"] > 0 and z["gesamt_s"] >= z["modell_rechenzeit_s"] + z["modell_wartezeit_s"] + z["sandbox_s"]


def test_code_and_tests_are_generated_in_parallel_with_identical_result(tmp_path):
    seq = Pipeline(tmp_path / "a", llm=SlowLLM(_script(), 0.4), reviewer=FakeReviewer(), source_root=ROOT)
    par = Pipeline(tmp_path / "b", llm=SlowLLM(_script(), 0.4), reviewer=FakeReviewer(), source_root=ROOT, parallel=2)
    a = seq.run(seq.new_job("Zaehle die Woerter in einem Text")["id"])
    b = par.run(par.new_job("Zaehle die Woerter in einem Text")["id"])
    assert a["status"] == b["status"] == "awaiting_approval"
    assert a["code_sha256"] == b["code_sha256"] and a["tests_source"] == b["tests_source"]
    assert seq.llm.peak == 1 and par.llm.peak == 2            # nur im parallelen Betrieb ueberlappen die Anfragen
    assert len(b["model"]["calls"]) == 3


def test_independent_jobs_do_not_block_each_other(tmp_path):
    import threading, time
    p = Pipeline(tmp_path / "data", llm=SlowLLM(_script(2), 0.5), reviewer=FakeReviewer(), source_root=ROOT, parallel=2)
    ids = [p.new_job("Zaehle die Woerter in einem Text")["id"], p.new_job("Zaehle Woerter, zweiter Auftrag")["id"]]
    started = time.monotonic()
    ts = [threading.Thread(target=p.run, args=(i,)) for i in ids]
    [t.start() for t in ts]
    [t.join() for t in ts]
    elapsed = time.monotonic() - started
    jobs = [p.jobs.get(i) for i in ids]
    assert p.llm.peak >= 2                                    # die Auftraege liefen wirklich gleichzeitig
    assert all(j["status"] in ("awaiting_approval", "covered", "failed") for j in jobs)
    assert max(j["zeiten"]["warteschlange_s"] for j in jobs) < 0.3, [j["zeiten"] for j in jobs]


def test_failure_in_parallel_generation_is_reported_like_sequential(tmp_path):
    script = {"analyse": [json.dumps(SPEC)], "code": [], "tests": [block(TESTS)]}
    p = Pipeline(tmp_path / "data", llm=FakeLLM(script), reviewer=FakeReviewer(), source_root=ROOT, parallel=2)
    job = p.run(p.new_job("Zaehle die Woerter in einem Text")["id"])
    assert job["status"] == "blocked" and "kein Skript fuer code" in job["status_reason"]


def test_valid_review_is_reused_for_identical_material_only(tmp_path):
    rv = FakeReviewer()
    p = Pipeline(tmp_path / "data", llm=FakeLLM(_script(2)), reviewer=rv, source_root=ROOT)
    first = p.run(p.new_job("Zaehle die Woerter in einem Text")["id"])
    assert first["status"] == "awaiting_approval" and rv.n == 1 and first["codex"]["wiederverwendet"] == 0
    # dasselbe Material noch einmal pruefen (z. B. nach einem Neustart): kein zweiter Aufruf des Pruefers
    again = p._codex_review(first, first.get("requirement_full") or first["description"], first["spec"], "Wiederholung")
    assert rv.n == 1 and again["passed"] and again.get("wiederverwendet_von")
    assert any(e["type"] == "PRUEFUNG_WIEDERVERWENDET" for e in first["events"])
    # geaenderter Code = anderes Material = neue Pruefung
    first["code"] = first["code"] + "\n# geaendert\n"
    p._codex_review(first, first["description"], first["spec"], "Nach Aenderung")
    assert rv.n == 2


def test_unavailable_review_is_never_cached(tmp_path):
    rv = FakeReviewer(available=False)
    p = Pipeline(tmp_path / "data", llm=FakeLLM(_script()), reviewer=rv, source_root=ROOT)
    job = p.run(p.new_job("Zaehle die Woerter in einem Text")["id"])
    assert job["status"] == "blocked" and not list(p.review_cache.glob("*.json"))


def test_bedrock_dev_adapter_never_leaks_the_key_and_uses_fixed_region(tmp_path, monkeypatch):
    """The key is read only for the header; it never appears in results, status or error texts."""
    import sys, urllib.error, io
    sys.path.insert(0, str(ROOT / "tools"))
    import bedrock_ergo_client as bc
    secret = "ABSK-geheim-0123456789"
    keyfile = tmp_path / "k.key"
    keyfile.write_text("AWS_BEARER_TOKEN_BEDROCK=" + secret + "\n")
    keyfile.chmod(0o600)
    monkeypatch.setattr(bc, "KEY_FILE", keyfile)
    monkeypatch.setattr(bc.time, "sleep", lambda s: None)
    seen = []

    class Resp:
        def __init__(self, payload): self.payload = payload
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps(self.payload).encode()

    def fake_urlopen(req, timeout=0):
        seen.append((req.full_url, req.headers.get("Authorization"), json.loads(req.data)))
        body = json.loads(req.data)
        if body["model"] == "eu.amazon.ergo-1.0":
            raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, io.BytesIO(
                ("unknown model; header was Bearer " + secret).encode()))
        return Resp({"choices": [{"message": {"content": "hallo"}, "finish_reason": "stop"}],
                     "usage": {"prompt_tokens": 7, "completion_tokens": 3}})

    monkeypatch.setattr(bc.urllib.request, "urlopen", fake_urlopen)
    c = bc.BedrockErgoClient()
    st = c.status()
    assert st["available"] and "eu-north-1" in st["via"] and "global.amazon.ergo-1.0" in st["via"]
    res = c.chat("sys", "frage", purpose="code")
    assert res.text == "hallo" and res.prompt_tokens == 7 and res.model == "bedrock:ergo-1.0"
    assert all(u.startswith("https://bedrock-runtime.eu-north-1.amazonaws.com/") for u, _, _ in seen)
    assert all(a == "Bearer " + secret for _, a, _ in seen)
    assert all("temperature" not in b for _, _, b in seen)      # Ergo lehnt jede Temperatur ausser 1 ab
    assert seen[-1][2]["max_tokens"] == 8000 + bc.REASONING_HEADROOM      # Raum fuers Nachdenken kommt dazu
    c.chat("sys", "frage", purpose="code", think=False, max_tokens=16000)
    assert seen[-1][2]["reasoning_effort"] == "low" and seen[-1][2]["max_tokens"] == bc.MAX_OUTPUT_TOKENS
    assert "kurz nach" in seen[-1][2]["messages"][0]["content"]         # Wiederholung: volles Budget, knapp denken
    assert secret not in json.dumps(st) and secret not in json.dumps(res.evidence())
    # Fehlertexte: der Schluessel wird ersetzt, auch wenn der Dienst ihn zurueckspiegelt
    monkeypatch.setattr(bc, "MODEL_IDS", ("eu.amazon.ergo-1.0",))
    bad = bc.BedrockErgoClient().status()
    assert not bad["available"] and secret not in bad["reason"] and "[SCHLUESSEL]" in bad["reason"]
    # Schluesselformate: nackt, mit Base64-Auffuellung ("="), als Zuweisung, mit export
    for inhalt, erwartet in (("abcDEF123==\n", "abcDEF123=="), ("ABSKabc=\n", "ABSKabc="), ("export AWS_BEARER_TOKEN_BEDROCK='x=y=='\n", "x=y=="),
                             ("# Kommentar\nAWS_BEARER_TOKEN_BEDROCK=tok123\n", "tok123")):
        keyfile.write_text(inhalt); keyfile.chmod(0o600)
        assert bc._key() == erwartet, inhalt
    # fuer andere lesbare Schluesseldatei: Aufruf verweigert
    keyfile.chmod(0o644)
    assert "lesbar" in bc.BedrockErgoClient().status()["reason"]


def test_ha_history_benchmark_accepts_reference_and_rejects_wrong_solutions():
    """The hidden benchmark for the historical sensor evaluation: an independent reference solution
    passes every criterion; an empty stub and a solution without meter-reset handling do not."""
    import importlib.util
    from hermes_cap.benchmarks import ha_history as b
    spec = importlib.util.spec_from_file_location("ref_ha_history", ROOT / "tests" / "data" / "ref_ha_history.py")
    ref = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ref)
    good = b.evaluate(ref.run)
    assert good["passed"] and good["precision"] == 1.0 and good["recall"] == 1.0, good["kriterien"]
    assert "0,002" in good["toleranzen"]
    assert not b.evaluate(lambda t, p: {})["passed"]

    def no_reset(text, params):
        out = ref.run(text, params)
        for s in out.get("sensors", []):
            if s["kind"] == "counter" and s["change"] is not None:
                s["change"] = round(s["last"] - s["first"], 3)
        return out
    bad = b.evaluate(no_reset)
    assert not bad["passed"] and not bad["kriterien"]["K3_zaehler_verbrauch_und_reset"]

    def no_window(text, params):
        return ref.run(text, {k: v for k, v in params.items() if k not in ("start", "end")})
    assert not b.evaluate(no_window)["kriterien"]["K2_zeitfenster_halboffen"]
    # the benchmark data is synthetic and the contract tells the developer nothing about it
    assert "sensor.wohnzimmer" not in b.CONTRACT


# ── Befundkorrektur durch das Entwicklermodell, Vorabpruefung der Freigabevoraussetzungen ─────────

def _fix_answer(code=FIXED, tests=MORE_TESTS):
    return "AENDERUNG: Grenzfall abgefangen\n" + block(code) + "\n" + block(tests)


@needs_bwrap
def test_developer_model_fixes_review_findings_itself(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_CAP_ENTWICKLER_KORREKTUR", "1")
    rv = FakeReviewer(verdicts=("nicht_bestanden", "bestanden"))
    p = make(tmp_path, dict(HAPPY, befundkorrektur=[_fix_answer()]), reviewer=rv)
    job = run(p)
    assert job["status"] == "awaiting_approval", job["status_reason"]
    assert job["origin"] == "modell_nach_befund_korrigiert" and job["version"] == "0.2.0"
    assert job["finalization"]["durch"] == "Entwicklermodell" and rv.finalize_inputs == []   # Codex nicht noetig
    assert job["code"] == FIXED and len(job["test_report"]["tests"]) == 8
    assert rv.review_inputs[1]["code"] == FIXED                    # separate Abschlusspruefung sieht den Endstand
    assert "falsch" in [c for c in p.llm.calls if c[0] == "befundkorrektur"][0][1]   # Befunde gingen ans Modell
    assert len(p.statistics()["modell_nach_befund_korrigiert"]) == 1


@needs_bwrap
def test_developer_fix_may_not_weaken_tests_and_codex_follows(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_CAP_ENTWICKLER_KORREKTUR", "1")
    fewer = TESTS.replace('"test_g": "fehlerfall"}', '}').split("def test_g")[0]
    rv = FakeReviewer(verdicts=("nicht_bestanden", "bestanden"),
                      finalize_results=[{"capability_py": FIXED, "tests_py": MORE_TESTS}])
    p = make(tmp_path, dict(HAPPY, befundkorrektur=[_fix_answer(tests=fewer), "kein Code"]), reviewer=rv)
    job = run(p)
    assert job["status"] == "awaiting_approval", job["status_reason"]
    assert job["origin"] == "codex_finalisiert"                    # Modellkorrektur verworfen, regulaerer Weg
    assert any(e["type"] == "MODELLKORREKTUR_GESCHEITERT" for e in job["events"])


@needs_bwrap
def test_missing_approval_prerequisites_are_detected_before_development(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_MC_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("HERMES_MC_PUBLIC_KEY_FILE", raising=False)
    p = make(tmp_path, HAPPY)
    ok, missing = p.freigabe_bereit()
    assert not ok and "Ed25519" in missing[0]
    job = run(p)
    assert job["events"][1]["type"] == "FREIGABEVORAUSSETZUNG_FEHLT"       # direkt nach START
    assert job["status"] == "awaiting_approval" and "nicht moeglich" in job["approval"]["detail"]
    monkeypatch.setenv("HERMES_CAP_FREIGABE_VORAB", "streng")
    p2 = make(tmp_path / "streng", HAPPY)
    job2 = run(p2)
    assert job2["status"] == "blocked" and p2.llm.calls == []               # kein Modellaufruf, keine Kosten
    monkeypatch.setenv("HERMES_MC_PUBLIC_KEY", "ab" * 32)
    p3 = make(tmp_path / "bereit", HAPPY)
    assert p3.freigabe_bereit() == (True, [])
    assert run(p3)["status"] == "awaiting_approval"


# ── Ereignisgesteuerte Weiterverarbeitung: Ersatzmodell, Schutz vor Doppelausfuehrung und Schleifen ──

class _Quota(LLMClient):
    def __init__(self, error):
        self.error, self.n = error, 0

    def status(self):
        return {"available": True, "model": "leer", "reason": ""}

    def chat(self, system, user, *, purpose, **kw):
        self.n += 1
        raise LLMUnavailable(self.error, kontingent=self.error.startswith("HTTP 429"))


@needs_bwrap
def test_exhausted_quota_switches_immediately_to_qualified_substitute(tmp_path):
    from hermes_cap.llm.fallback import FallbackClient
    leer = _Quota("HTTP 429: Too many requests - usage limit reached")
    fb = FallbackClient([("leer", leer), ("ersatz", FakeLLM(HAPPY))])
    p = Pipeline(tmp_path / "data", llm=fb, reviewer=FakeReviewer(), source_root=None)
    job = run(p)
    assert job["status"] == "awaiting_approval", job["status_reason"]
    assert leer.n == 1                                   # erschoepftes Modell wird nicht erneut bemueht
    assert fb.wechsel[0]["von"] == "leer" and fb.wechsel[0]["nach"] == "ersatz"
    assert job["model"]["name"] == "fake-model"


def test_other_errors_are_not_hidden_by_a_model_switch_and_switches_are_bounded():
    from hermes_cap.llm import fallback
    ersatz = FakeLLM(HAPPY)
    fb = fallback.FallbackClient([("defekt", _Quota("HTTP 400: ungueltige Anfrage")), ("ersatz", ersatz)])
    with pytest.raises(LLMUnavailable, match="400"):
        fb.chat("s", "u", purpose="analyse")
    assert ersatz.calls == [] and fb.wechsel == []
    alle = fallback.FallbackClient([("a", _Quota("HTTP 429: quota exceeded")), ("b", _Quota("HTTP 429: rate limit exceeded"))])
    with pytest.raises(LLMUnavailable, match="aller qualifizierten Modelle"):
        alle.chat("s", "u", purpose="analyse")
    assert alle.status()["available"] is False           # beide gesperrt: kein Pendeln, kein Dauerversuch


@needs_bwrap
def test_job_runs_exactly_once_and_model_calls_are_capped(tmp_path, monkeypatch):
    p = make(tmp_path, HAPPY)
    job = p.new_job("Woerter zaehlen")
    p.run(job["id"])
    calls = len(p.llm.calls)
    again = p.run(job["id"])                             # zweiter Ausloeser desselben Auftrags
    assert len(p.llm.calls) == calls and again["status"] == "awaiting_approval"
    assert sum(1 for e in again["events"] if e["type"] == "START") == 1
    monkeypatch.setattr(pipeline_module, "MAX_MODEL_CALLS", 1)
    p2 = make(tmp_path / "grenze", HAPPY)
    job2 = run(p2)
    assert job2["status"] == "failed" and "Obergrenze" in job2["status_reason"] and len(p2.llm.calls) == 1


@needs_bwrap
def test_correction_job_lets_the_developer_model_fix_findings_of_an_existing_capability(tmp_path):
    rv = FakeReviewer(verdicts=("nicht_bestanden", "bestanden"))
    p = make(tmp_path, {"befundkorrektur": [_fix_answer(), _fix_answer()]}, reviewer=rv)
    quelle = {"job": "alt12345", "requirement": "Woerter zaehlen", "spec": SPEC, "code": GOOD, "tests": TESTS,
              "verdict": {"begruendung": "Randfall", "befunde": [{"schwere": "mittel", "text": "OverflowError"}]}}
    job = p.new_correction_job(quelle)
    p.run(job["id"])
    job = p.jobs.get(job["id"])
    assert job["status"] == "review_failed" or job["status"] == "awaiting_approval"
    assert "OverflowError" in p.llm.calls[0][1]                       # Befund ging an das Entwicklermodell
    assert len(rv.review_inputs) >= 1 and rv.finalize_inputs == []    # Codex prueft nur, korrigiert nicht
    assert p.store.get("text.word_count", "0.1.0").implementation.code_sha256 != job["code_sha256"]


@needs_bwrap
def test_review_findings_of_the_change_itself(tmp_path, monkeypatch):
    from hermes_cap.llm import fallback
    # Anfragefehler mit dem Wort "quota" ist KEIN Kontingentfall
    assert not fallback.kontingent_erschoepft(LLMUnavailable("HTTP 429: too many requests"))   # Text allein zaehlt nicht
    assert fallback.kontingent_erschoepft(LLMUnavailable("limit", kontingent=True))
    # zweite Instanz auf demselben Auftragsspeicher fuehrt denselben Auftrag nicht noch einmal aus
    p = make(tmp_path, HAPPY)
    job = p.new_job("Woerter zaehlen")
    import fcntl
    fd = os.open(p.jobs.dir / f"{job['id']}.sperre", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)             # "anderer Prozess" haelt den Auftrag
    assert p.run(job["id"])["status"] == "queued" and p.llm.calls == []
    os.close(fd)                                               # Prozess beendet/abgestuerzt: Sperre ist frei
    assert p.run(job["id"])["status"] == "awaiting_approval"   # keine verwaiste Sperre
    # Fehler in der Vorabpruefung setzt den Auftrag nicht fest
    p2 = make(tmp_path / "b", HAPPY)
    monkeypatch.setattr(p2, "freigabe_bereit", lambda: (_ for _ in ()).throw(RuntimeError("kaputt")))
    assert run(p2)["status"] == "failed"
    # Kill Switch waehrend der Modellkorrektur bricht ab und faellt NICHT auf Codex zurueck
    rv = FakeReviewer(verdicts=("nicht_bestanden", "bestanden"),
                      finalize_results=[{"capability_py": FIXED, "tests_py": MORE_TESTS}])
    p3 = make(tmp_path / "c", HAPPY, reviewer=rv)
    orig = p3._ask

    def ask(job, purpose, *a, **k):
        if purpose == "befundkorrektur":
            raise pipeline_module.Blocked("Kill Switch aktiv: Test")
        return orig(job, purpose, *a, **k)
    monkeypatch.setattr(p3, "_ask", ask)
    job3 = run(p3)
    assert job3["status"] == "blocked" and rv.finalize_inputs == []


@needs_bwrap
def test_correction_job_keeps_safety_gate_and_substitute_attempts_count(tmp_path):
    from hermes_cap.llm.fallback import FallbackClient
    p = make(tmp_path, {})
    job = p.new_correction_job({"job": "x", "requirement": "r", "spec": SPEC, "code": GOOD, "tests": TESTS,
                                "verdict": {"sicherheitsbedenken": ["liest Dateien"], "befunde": []}})
    p.run(job["id"])
    assert p.jobs.get(job["id"])["status"] == "blocked" and p.llm.calls == []
    fb = FallbackClient([("leer", _Quota("HTTP 429: limit")), ("ersatz", FakeLLM(HAPPY))])
    p2 = Pipeline(tmp_path / "z", llm=fb, reviewer=FakeReviewer(), source_root=None)
    job2 = run(p2)
    assert job2["model"]["anfragen"] == len(job2["model"]["calls"]) + 1     # der Fehlversuch zaehlt mit


def test_developer_may_not_change_existing_tests():
    assert pipeline_module.unveraenderte_tests(TESTS, MORE_TESTS) == ""
    assert "veraendert" in pipeline_module.unveraenderte_tests(TESTS, VACUOUS + "\n")
    assert "entfernt" in pipeline_module.unveraenderte_tests(MORE_TESTS, TESTS)
