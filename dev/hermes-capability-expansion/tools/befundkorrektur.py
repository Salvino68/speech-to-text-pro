#!/usr/bin/env python3
"""
befundkorrektur.py <auftrag.json> <ausgabe_verzeichnis> <modell>[,<ersatzmodell>...]

Korrekturauftrag in ISOLIERTER Arbeitsumgebung: Der Code eines frueheren Auftrags wird mit den Befunden
seiner unabhaengigen Pruefung an das Entwicklermodell gegeben (Code korrigieren, Grenzfalltests ergaenzen).
Ausgangsstand und Korrektur durchlaufen dieselben Sandbox-Pruefungen, danach prueft Codex unabhaengig.
Der Quellauftrag und das Register des Dienstes werden nur gelesen, nie veraendert; nichts wird freigegeben.
"""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from hermes_cap.autonomy.pipeline import Pipeline  # noqa: E402
from model_comparison import make_client  # noqa: E402


def main():
    quelle = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    out = Path(sys.argv[2]).resolve()
    quelle_pfad = Path(sys.argv[1]).resolve()
    # Isolation wird geprueft, nicht nur zugesagt: neues, leeres Verzeichnis ausserhalb des Datenbestands der Quelle.
    if out.exists() and any(out.iterdir()):
        sys.exit("Ausgabeverzeichnis ist nicht leer - Korrekturauftraege laufen nur in einer neuen Arbeitsumgebung.")
    quell_daten = quelle_pfad.parent.parent          # .../<datenverzeichnis>/jobs/<auftrag>.json
    if out == quell_daten or quell_daten in out.parents or out in quelle_pfad.parents:
        sys.exit("Ausgabeverzeichnis liegt im Datenbestand der Quelle - verweigert.")
    review = quelle.get("review") or {}
    p = Pipeline(out, llm=make_client(sys.argv[3]), source_root=ROOT)
    job = p.new_correction_job({
        "job": quelle["id"], "requirement": quelle.get("requirement_full") or quelle["description"],
        "spec": quelle["spec"], "code": quelle["code"], "tests": quelle["tests_source"],
        "acceptance": quelle.get("acceptance"),
        "verdict": review.get("verdict") or {}})
    started = time.monotonic()
    p.run(job["id"])
    job = p.jobs.get(job["id"])
    m = job["model"]
    result = {"quelle": quelle["id"], "auftrag": job["id"], "modell": m["name"], "status": job["status"],
              "herkunft": job.get("origin"), "grund": job["status_reason"], "version": job.get("version"),
              "tests": (job.get("test_report") or {}).get("passed"), "zeiten": job.get("zeiten"),
              "abgeschnittene_antworten": job.get("truncated_calls"), "wanduhr_s": round(time.monotonic() - started, 1),
              "prompt_tokens": m["prompt_tokens"], "completion_tokens": m["completion_tokens"],
              "pruefungen": [{"label": r.get("label"), "bestanden": r.get("passed"),
                              "befunde": (r.get("verdict") or {}).get("befunde")} for r in job.get("reviews") or []],
              "aenderungen": (job.get("finalization") or {}).get("aenderungen")}
    (out / "ergebnis.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=1))
    print("KORREKTUR-FERTIG", flush=True)


if __name__ == "__main__":
    main()
