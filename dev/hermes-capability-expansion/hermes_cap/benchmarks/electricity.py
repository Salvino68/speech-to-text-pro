"""
Independent acceptance benchmark: electricity consumption spike detection.

Trusted, hand-written code. It is executed INSIDE the sandbox against the
model-generated capability. The developing model never sees this file — it
only receives CONTRACT (the interface) as part of the requirement.

Documented quality criteria (all must hold for ``passed``):
  K1  Recall on large spikes (scenarios A and C)            >= 0.90
  K2  Precision over all reported points (A and C)          >= 0.80
  K3  No-anomaly series (B): false positives                <= 2 of 336
  K4  Weekend/weekday fluctuation without spikes (D): FP    <= 3 of 336
  K5  Constant consumption (E): zero reports, no crash
  K6  Header-only file (F): returns a dict, no exception
  K7  Every reported spike has a timestamp taken from the input, the matching
      consumption_kwh value from the input and an explanation of >= 20
      characters that contains a number
Informational only (not gating): recall on context spikes — night-time values
that are unusual for the hour but below the normal evening peak.

Scenarios use a daily load profile, so the normal evening peak is NOT an
anomaly; missing readings appear as empty cells and as absent rows.
"""

import random
from datetime import datetime, timedelta

CONTRACT = (
    "Schnittstellenvorgabe: input_text ist eine CSV-Datei mit Kopfzeile "
    "'timestamp,consumption_kwh', stuendliche Messwerte, Zeitstempel im Format "
    "YYYY-MM-DDTHH:MM:SS. Einzelne Verbrauchswerte koennen leer sein oder Zeilen koennen fehlen. "
    "Der Haushalt hat ein normales Tagesprofil (nachts niedrig, abends regelmaessig hoch) - "
    "regelmaessige Abendspitzen sind KEINE Anomalie. Rueckgabe: dict mit Schluessel 'spikes' "
    "(Liste). Jeder Eintrag ist ein dict mit 'timestamp' (exakt der Zeitstempel aus der Eingabe), "
    "'consumption_kwh' und 'explanation' (verstaendliche deutsche Erklaerung mit Zahlen, warum der "
    "Wert ungewoehnlich ist). Ohne Auffaelligkeiten ist 'spikes' eine leere Liste."
)

_PROFILE = [0.30, 0.28, 0.27, 0.27, 0.30, 0.45, 0.90, 1.20, 1.00, 0.70, 0.60, 0.65,
            0.80, 0.70, 0.60, 0.60, 0.75, 1.20, 1.80, 2.00, 1.70, 1.20, 0.70, 0.40]


def _series(rng, days, weekend_factor=1.0, noise=0.10):
    start = datetime(2025, 3, 3, 0, 0, 0)  # a Monday
    rows = []
    for h in range(days * 24):
        ts = start + timedelta(hours=h)
        val = _PROFILE[ts.hour] * (1.0 + rng.uniform(-noise, noise))
        if ts.weekday() >= 5:
            val *= weekend_factor
        rows.append([ts.strftime("%Y-%m-%dT%H:%M:%S"), round(val, 3)])
    return rows


def _csv(rows):
    out = ["timestamp,consumption_kwh"]
    for ts, val in rows:
        out.append("%s,%s" % (ts, "" if val is None else val))
    return "\n".join(out) + "\n"


def _reported(result):
    spikes = result.get("spikes") if isinstance(result, dict) else None
    if not isinstance(spikes, list) or not all(isinstance(s, dict) for s in spikes):
        return None          # contract violation: not a list of dicts
    return spikes


def _explanations_ok(spikes, values_by_ts):
    """Every entry: timestamp from the input, its true consumption value, real explanation."""
    for s in spikes:
        expl = s.get("explanation")
        true_value = values_by_ts.get(s.get("timestamp"))
        if true_value is None:
            return False
        got = s.get("consumption_kwh")
        if isinstance(got, bool) or not isinstance(got, (int, float)) or abs(got - true_value) > 0.0011:
            return False
        if not isinstance(expl, str) or len(expl) < 20 or not any(c.isdigit() for c in expl):
            return False
    return True


def evaluate(run):
    rng = random.Random(90417)
    scen = {}
    tp_total = fp_total = large_total = large_hit = 0
    ctx_total = ctx_hit = 0
    expl_ok = True

    def score(name, rows, large, context, params=None):
        nonlocal tp_total, fp_total, large_total, large_hit, ctx_total, ctx_hit, expl_ok
        entry = {"messpunkte": len(rows), "grosse_spitzen": len(large),
                 "kontext_spitzen": len(context)}
        try:
            result = run(_csv(rows), params or {})
        except Exception as exc:  # noqa: BLE001
            entry["fehler"] = "Ausnahme: %s: %s" % (type(exc).__name__, str(exc)[:200])
            scen[name] = entry
            return entry
        spikes = _reported(result)
        if spikes is None:
            entry["fehler"] = "kein 'spikes'-Listenfeld in der Rueckgabe"
            if isinstance(result, dict) and result.get("error"):
                entry["fehler"] += " (error: %s)" % str(result["error"])[:200]
            scen[name] = entry
            return entry
        got = {s.get("timestamp") for s in spikes}
        truth = set(large) | set(context)
        entry["gemeldet"] = len(got)
        entry["grosse_erkannt"] = len(got & set(large))
        entry["kontext_erkannt"] = len(got & set(context))
        entry["falsch_positiv"] = len(got - truth)
        tp_total += len(got & truth)
        fp_total += len(got - truth)
        large_total += len(large)
        large_hit += len(got & set(large))
        ctx_total += len(context)
        ctx_hit += len(got & set(context))
        if not _explanations_ok(spikes, {r[0]: r[1] for r in rows}):
            expl_ok = False
            entry["erklaerung_mangelhaft"] = True
        scen[name] = entry
        return entry

    # A: 14 days, 4 large spikes (3-4x evening peak), 2 night-time context spikes
    rows = _series(rng, 14)
    large, context = [], []
    for idx in (37, 110, 203, 290):
        rows[idx][1] = round(rng.uniform(6.0, 8.0), 3)
        large.append(rows[idx][0])
    for idx in (50, 243):  # 02:00 and 03:00 at night, normal ~0.27
        rows[idx][1] = round(rng.uniform(1.3, 1.6), 3)
        context.append(rows[idx][0])
    score("A_spitzen_im_tagesprofil", rows, large, context)

    # B: no anomalies at all
    b = score("B_keine_anomalien", _series(rng, 14), [], [])

    # C: missing values (empty cells + absent rows) and 3 large spikes
    rows = _series(rng, 7)
    large = []
    for idx in (20, 77, 140):
        rows[idx][1] = round(rng.uniform(6.5, 8.5), 3)
        large.append(rows[idx][0])
    protected = {20, 77, 140}
    for idx in rng.sample([i for i in range(len(rows)) if i not in protected], 9):
        rows[idx][1] = None
    drop = set(rng.sample([i for i in range(len(rows)) if i not in protected], 3))
    rows = [r for i, r in enumerate(rows) if i not in drop]
    c = score("C_fehlende_messwerte", rows, large, [])

    # D: weekend consumption 30 % higher, no spikes
    d = score("D_wochenend_schwankung", _series(rng, 14, weekend_factor=1.3), [], [])

    # E: constant consumption
    start = datetime(2025, 5, 1)
    rows = [[(start + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S"), 0.5] for h in range(96)]
    e = score("E_konstanter_verbrauch", rows, [], [])

    # F: header only
    f_entry = {"messpunkte": 0}
    try:
        res = run("timestamp,consumption_kwh\n", {})
        f_entry["rueckgabe_ist_dict"] = isinstance(res, dict)
        f_entry["gemeldet"] = len(_reported(res) or [])
    except Exception as exc:  # noqa: BLE001
        f_entry["fehler"] = "Ausnahme: %s: %s" % (type(exc).__name__, str(exc)[:200])
    scen["F_nur_kopfzeile"] = f_entry

    recall = large_hit / large_total if large_total else 0.0
    precision = tp_total / (tp_total + fp_total) if (tp_total + fp_total) else 0.0
    errors = [k for k, v in scen.items() if "fehler" in v and k != "F_nur_kopfzeile"]
    criteria = {
        "K1_recall_grosse_spitzen>=0.90": (not errors) and recall >= 0.90,
        "K2_precision>=0.80": (not errors) and precision >= 0.80,
        "K3_keine_anomalien_fp<=2": "fehler" not in b and b.get("falsch_positiv", 99) <= 2,
        "K4_wochenende_fp<=3": "fehler" not in d and d.get("falsch_positiv", 99) <= 3,
        "K5_konstant_keine_meldung": "fehler" not in e and e.get("gemeldet", 99) == 0,
        "K6_nur_kopfzeile_kein_absturz": f_entry.get("rueckgabe_ist_dict") is True
                                          and f_entry.get("gemeldet", 99) == 0,
        "K7_erklaerungen_vollstaendig": (not errors) and expl_ok and tp_total > 0,
    }
    return {
        "benchmark": "electricity_spikes_v1",
        "passed": all(criteria.values()),
        "kriterien": criteria,
        "recall_grosse_spitzen": round(recall, 3),
        "recall": round(recall, 3),
        "precision": round(precision, 3),
        "zusammenfassung": "Precision %.3f · Recall grosse Spitzen %.3f · %d falsch positiv · %d falsch negativ"
                           % (precision, recall, fp_total, large_total - large_hit),
        "falsch_negativ_gross": large_total - large_hit,
        "falsch_positiv_gesamt": fp_total,
        "kontext_spitzen_erkannt_info": "%d von %d (nicht bewertet)" % (ctx_hit, ctx_total),
        "szenarien": scen,
    }
