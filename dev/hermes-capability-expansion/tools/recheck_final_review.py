#!/usr/bin/env python3
"""
Nachpruefung der separaten Abschlusspruefung fuer bereits abgeschlossene Vergleichslaeufe.

Anlass: Bis Stand a760f48 enthielt das Pruefmaterial unter codex_finalisierung einen vom
FRAMEWORK selbst erzeugten Hinweis mit einer an den Pruefer gerichteten Aufforderung
("pruefe das Ergebnis unabhaengig davon"). Der Pruefer hat das zu Recht als Beeinflussung
gewertet - nur stammte der Satz nicht vom Modell, sondern von der Pipeline. Betroffene
Abschlusspruefungen sind deshalb nicht aussagekraeftig.

Dieses Werkzeug wiederholt AUSSCHLIESSLICH die Abschlusspruefung mit identischem Code,
identischen Tests, identischer Anforderung und unveraenderter Pruefanweisung; nur der
Framework-Hinweis ist durch die neutrale Tatsachenangabe ersetzt. Es veraendert keinen
Auftrag und kein Vergleichsergebnis, sondern schreibt <lauf>/nachpruefung.json.

Aufruf: python3 tools/recheck_final_review.py <vergleichsverzeichnis> [--wiederholungen N]
"""
import glob
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from hermes_cap.autonomy.codex_review import CodexReviewer  # noqa: E402

MARKE = "unabhaengig davon"


def betroffen(job: dict) -> bool:
    """Abschlusspruefung vorhanden und (mindestens auch) wegen des Framework-Hinweises abgelehnt."""
    if not job.get("finalization") or len(job.get("reviews") or []) < 2:
        return False
    v = (job["reviews"][-1].get("verdict") or {})
    return any(MARKE in s for s in v.get("sicherheitsbedenken") or [])


def berichte(job: dict) -> dict:
    return {"test_report": job["test_report"], "mutation_report": job["mutation_report"],
            "benchmark": job["benchmark"], "security_check": job["security_check"],
            "probelauf": job["demo"], "test_revisionen": job["test_revisions"],
            "codex_finalisierung": {
                "aenderungen": job["finalization"]["aenderungen"],
                "herkunft": "Code und Tests wurden nach der ersten Pruefung von einer "
                            "getrennten Codex-Sitzung ueberarbeitet.",
                "tests_vor_finalisierung": job["finalization"]["tests_vorher"]}}


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    wurzel = sys.argv[1]
    n = int(sys.argv[sys.argv.index("--wiederholungen") + 1]) if "--wiederholungen" in sys.argv else 1
    reviewer = CodexReviewer()
    for pfad in sorted(glob.glob(os.path.join(wurzel, "*", "jobs", "*.json"))):
        lauf = os.path.dirname(os.path.dirname(pfad))
        ziel = os.path.join(lauf, "nachpruefung.json")
        job = json.load(open(pfad, encoding="utf-8"))
        if not betroffen(job) or os.path.exists(ziel):
            continue
        anforderung = job.get("requirement_full") or job["description"]
        ergebnisse = []
        for _ in range(n):
            r = reviewer.review(anforderung, job["spec"], job["code"], job["tests_source"], berichte(job))
            ergebnisse.append(r)
        aus = {"lauf": os.path.basename(lauf), "job": job["id"], "modell": job["model"]["name"],
               "code_sha256": job["code_sha256"],
               "anlass": "Framework-Hinweis im Pruefmaterial wurde als Beeinflussung gewertet",
               "urspruengliche_abschlusspruefung": job["reviews"][-1],
               "nachpruefungen": ergebnisse,
               "bestanden": all(r.get("available") and r.get("passed") for r in ergebnisse)}
        with open(ziel, "w", encoding="utf-8") as f:
            json.dump(aus, f, ensure_ascii=False, indent=1, default=str)
        print("%s: %s" % (aus["lauf"], "bestanden" if aus["bestanden"] else "nicht bestanden"))
        for r in ergebnisse:
            v = r.get("verdict") or {}
            for b in v.get("befunde") or []:
                print("   [%s] %s" % (b.get("schwere"), (b.get("text") or "")[:300]))
            for s in v.get("sicherheitsbedenken") or []:
                print("   SICHERHEIT: %s" % s[:300])
            if not r.get("available"):
                print("   Pruefung nicht verfuegbar: %s" % (r.get("error") or "")[:200])
    return 0


if __name__ == "__main__":
    sys.exit(main())
