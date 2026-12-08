#!/usr/bin/env python3
"""
capability_uebernehmen.py <quelle_datenverzeichnis> <auftrag_id> <ziel_datenverzeichnis>

Uebernimmt ein bereits entwickeltes und unabhaengig geprueftes Ergebnis (Auftrag im Zustand awaiting_approval)
UNVERAENDERT in das Datenverzeichnis des Capability Centers - ohne neue Entwicklung und ohne Freigabe. Danach steht
die Faehigkeit dort im Zustand PENDING_REVIEW; freigeben kann sie nur Mission Control per Signatur.

Voraussetzung: Der Dienst des Zielverzeichnisses ist gestoppt (kein gleichzeitiger Schreiber). Abbruch ohne
Aenderung, wenn die Pruefsumme des Codes, der Manifest-Hash oder der Zustand nicht stimmen.
"""
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hermes_cap.approval.gate import ApprovalGate  # noqa: E402
from hermes_cap.audit.log import AuditLog  # noqa: E402
from hermes_cap.autonomy.pipeline import _sha256  # noqa: E402
from hermes_cap.registry.schema import CapabilityStatus  # noqa: E402
from hermes_cap.registry.store import CapabilityStore  # noqa: E402


ERLAUBT = {"capability.py", "tests.py", "spec.json", "report.json", "README.md"}   # nur diese Artefakte, nur echte Dateien


def uebernehmen(quelle: Path, auftrag: str, ziel: Path) -> dict:
    quelle, ziel = Path(quelle).resolve(), Path(ziel).resolve()
    if not auftrag.isalnum():
        raise SystemExit("Auftragskennung ungueltig")
    jfile = quelle / "jobs" / f"{auftrag}.json"
    job = json.loads(jfile.read_text(encoding="utf-8"))
    if job.get("status") != "awaiting_approval" or (job.get("approval") or {}).get("state") != "wartet":
        raise SystemExit("Der Auftrag liegt nicht zur Freigabe vor (Status: %s)" % job.get("status"))
    if job.get("verified") is not True or (job.get("review") or {}).get("passed") is not True:
        raise SystemExit("Der Auftrag ist nicht verifiziert oder die unabhaengige Pruefung ist nicht bestanden")
    cap_id, version = job["cap_id"], job["version"]
    qdir = quelle / "capabilities" / cap_id / version
    zdir = ziel / "capabilities" / cap_id / version
    if _sha256((qdir / "capability.py").read_text(encoding="utf-8")) != job["code_sha256"]:
        raise SystemExit("Integritaetsfehler: Code weicht von der geprueften Pruefsumme ab")
    dateien = list(qdir.iterdir())
    if any(f.is_symlink() or not f.is_file() or f.name not in ERLAUBT for f in dateien):
        raise SystemExit("Das Artefaktverzeichnis enthaelt unerwartete Eintraege (nur %s als echte Dateien erlaubt)" % ", ".join(sorted(ERLAUBT)))
    if zdir.exists() or (ziel / "jobs" / f"{auftrag}.json").exists():
        raise SystemExit("Im Ziel gibt es diese Faehigkeit oder diesen Auftrag bereits - nichts geaendert")
    if any(json.loads(f.read_text(encoding="utf-8")).get("status") in ("queued", "running")
           for f in (ziel / "jobs").glob("*.json")):
        raise SystemExit("Im Ziel laufen noch Auftraege - nichts geaendert")

    cap = CapabilityStore(str(quelle / "registry.json"), allow_activation=False).get(cap_id, version)
    if cap.status != CapabilityStatus.PENDING_REVIEW:
        raise SystemExit("Quelle: Faehigkeit ist nicht PENDING_REVIEW")
    if ApprovalGate().manifest_hash(cap) != job["manifest_hash"]:
        raise SystemExit("Manifest-Hash der Quelle stimmt nicht mit dem Auftrag ueberein")
    cap.status, cap.approval = CapabilityStatus.DRAFT, None

    # Ab hier wird geschrieben. Zuerst in ein Zwischenverzeichnis kopieren und die KOPIERTEN Bytes pruefen (die Quelle
    # koennte sich zwischen Pruefung und Kopie aendern); dann Registry (gleiche Uebergaenge wie in der Pipeline), Auftrag,
    # Audit. Scheitert ein Schritt, wird alles zurueckgenommen, was dieses Werkzeug geschrieben hat.
    reg, audit_datei = ziel / "registry.json", ziel / "audit.jsonl"
    alt = {f: (f.read_bytes() if f.exists() else None) for f in (reg, audit_datei)}
    chk = audit_datei.with_name(audit_datei.name + ".checkpoint")
    alt[chk] = chk.read_bytes() if chk.exists() else None
    jobdatei, tmpdir, umbenannt = ziel / "jobs" / f"{auftrag}.json", None, False
    try:
        zdir.parent.mkdir(parents=True, exist_ok=True)
        tmpdir = Path(tempfile.mkdtemp(prefix=".uebernahme-", dir=zdir.parent))      # exklusiv angelegt: gehoert nur diesem Lauf
        for f in dateien:
            shutil.copyfile(f, tmpdir / f.name, follow_symlinks=False)
        if _sha256((tmpdir / "capability.py").read_text(encoding="utf-8")) != job["code_sha256"]:
            raise SystemExit("Integritaetsfehler: der kopierte Code weicht von der geprueften Pruefsumme ab - nichts uebernommen")
        store = CapabilityStore(str(reg), allow_activation=False)
        store.add(cap)
        store.update_status(cap_id, version, CapabilityStatus.PENDING_REVIEW, actor="hermes")
        if ApprovalGate().manifest_hash(store.get(cap_id, version)) != job["manifest_hash"]:
            raise SystemExit("Manifest-Hash im Ziel weicht ab - nichts uebernommen")
        os.rename(tmpdir, zdir)
        umbenannt = True
        job["artifacts"] = {"path": str(zdir), "git_commit": (job.get("artifacts") or {}).get("git_commit")}
        job["uebernommen_aus"] = {"verzeichnis": str(quelle), "zeit": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        tmp = jobdatei.with_suffix(".tmp")
        tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, jobdatei)
        AuditLog(str(audit_datei)).append("capability_imported", cap_id, version, "hermes", "ok",
                                          {"job": auftrag, "code_sha256": job["code_sha256"],
                                           "manifest_hash": job["manifest_hash"], "quelle": str(quelle)})
    except BaseException:
        if tmpdir is not None and not umbenannt:
            shutil.rmtree(tmpdir, ignore_errors=True)
        if umbenannt:
            shutil.rmtree(zdir, ignore_errors=True)
        jobdatei.unlink(missing_ok=True)
        jobdatei.with_suffix(".tmp").unlink(missing_ok=True)
        for f, inhalt in alt.items():
            if inhalt is None:
                f.unlink(missing_ok=True)
            else:
                f.write_bytes(inhalt)
        raise
    return {"cap_id": cap_id, "version": version, "job": auftrag, "manifest_hash": job["manifest_hash"],
            "code_sha256": job["code_sha256"]}


if __name__ == "__main__":
    if len(sys.argv) != 4:
        sys.exit(__doc__)
    print(json.dumps(uebernehmen(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])), indent=1))
