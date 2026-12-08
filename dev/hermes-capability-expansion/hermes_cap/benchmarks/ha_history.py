"""
Independent acceptance benchmark: historical sensor evaluation (Home-Assistant style).

Trusted, hand-written code, executed INSIDE the sandbox against the generated
capability. All data is SYNTHETIC (seeded random numbers) - no real measurement
of any household is contained here or sent anywhere. The developing model and
the reviewer never see this file, only CONTRACT.

Documented quality criteria (all must hold for ``passed``):
  K1  statistics of measurement sensors (count, min, max, mean, first, last, change)
  K2  the time window is half-open [start, end): readings outside are not used
  K3  counter sensors: consumption as sum of increases, a meter reset is handled
  K4  buckets (hour / day, UTC-aligned): correct, chronological, only non-empty,
      and the bucket changes of a counter add up to its total change
  K5  robustness: unsorted readings, numeric strings, 'unavailable'/'unknown' and
      unreadable timestamps are ignored and counted
  K6  chart: well-formed SVG, one polyline per measurement sensor with exactly
      `count` points, one rect per counter bucket, every sensor name present
  K7  empty window -> nulls, invalid input -> {"error": ...}; never an exception
Tolerance (disclosed to reviewers through the report): numeric values may differ
from the reference by at most 0.002.
precision / recall are computed over all expected numeric result fields.
"""
import json
import random
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

CONTRACT = (
    "Schnittstellenvorgabe: input_text ist ein JSON-Objekt {\"sensors\": [...]}. Jeder Sensor ist ein Objekt "
    "mit 'entity_id' (Text), 'name' (Text), 'unit' (Text), 'kind' ('measurement' fuer Messwerte wie "
    "Temperatur oder Luftfeuchtigkeit, 'counter' fuer fortlaufende Zaehlerstaende wie Energie in kWh) und "
    "'readings': Liste von Paaren [zeitpunkt, wert]. zeitpunkt hat das Format YYYY-MM-DDTHH:MM:SSZ (UTC). "
    "wert ist eine Zahl oder ein Text; Texte, die eine Zahl darstellen (z. B. \"21.5\"), zaehlen als Zahl. "
    "Messungen mit unlesbarem Zeitpunkt oder nicht numerischem Wert (z. B. \"unavailable\", \"unknown\") "
    "werden ignoriert und je Sensor in 'ignored' gezaehlt. Die Messungen sind nicht sortiert. "
    "Parameter (alle optional): 'start' und 'end' (gleiches Zeitformat) begrenzen den Zeitraum halboffen: "
    "start <= zeitpunkt < end; fehlt einer, ist die Seite offen. 'bucket' ist 'none' (Standard), 'hour' oder "
    "'day' (Grenzen in UTC). 'chart' (Standard true) schaltet die Grafik. "
    "Rueckgabe: dict mit 'sensors': je Eingabesensor in gleicher Reihenfolge ein dict mit 'entity_id', "
    "'kind', 'unit', 'count' (gueltige Messungen im Zeitraum), 'ignored', 'min', 'max', 'mean' "
    "(arithmetisches Mittel), 'first', 'last' (zeitlich erste und letzte gueltige Messung im Zeitraum), "
    "'change' und 'buckets'. Fuer 'measurement' ist change = last - first. Fuer 'counter' sind min, max und "
    "mean null, und change ist der Verbrauch: die Summe aller Anstiege zwischen zeitlich aufeinander "
    "folgenden gueltigen Messungen im Zeitraum; sinkt der Zaehlerstand, wurde der Zaehler zurueckgesetzt, "
    "dann zaehlt der neue Stand vollstaendig als Verbrauch seit dem Zuruecksetzen. 'buckets' ist bei "
    "bucket='none' eine leere Liste, sonst chronologisch je nicht leerem Zeitabschnitt ein dict mit 'start' "
    "(Beginn des Abschnitts im Zeitformat), 'count', 'min', 'max', 'mean', 'change'; bei 'counter' sind "
    "min, max, mean null und change ist der Verbrauchsanteil, wobei jeder Anstieg dem Abschnitt der "
    "SPAETEREN der beiden Messungen zugerechnet wird (die erste Messung im Zeitraum traegt 0 bei), sodass "
    "die Summe der Abschnitte dem gesamten change entspricht; bei 'measurement' ist change im Abschnitt "
    "letzter minus erster Wert des Abschnitts. Alle Zahlen sind auf 3 Nachkommastellen gerundet. Hat ein "
    "Sensor im Zeitraum keine gueltige Messung, ist count 0, min/max/mean/first/last/change sind null und "
    "buckets ist leer. Ist chart true, enthaelt die Rueckgabe zusaetzlich 'chart_svg': ein wohlgeformtes "
    "SVG-Dokument als Text (Wurzelelement svg mit width und height). Darin steht fuer jeden "
    "'measurement'-Sensor mit count >= 2 genau ein polyline-Element mit dem Attribut data-entity = "
    "entity_id, dessen Attribut points genau count Punkte der Form x,y enthaelt (durch Leerzeichen "
    "getrennt, zeitlich geordnet), fuer jeden 'counter'-Sensor je Eintrag in buckets genau ein rect-Element "
    "mit data-entity = entity_id, und der Name jedes Sensors kommt als Text im Dokument vor. Bei chart false "
    "fehlt 'chart_svg'. Fehler (kein gueltiges JSON, 'sensors' fehlt oder ist keine Liste, unbekannter "
    "bucket, unlesbares start/end, start >= end) ergeben {\"error\": \"...\"}."
)

TOL = 0.002
FMT = "%Y-%m-%dT%H:%M:%SZ"


def _ts(dt):
    return dt.strftime(FMT)


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip())
        except ValueError:
            return None
    return None


def _parse(t):
    try:
        return datetime.strptime(t, FMT).replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def _r(x):
    return None if x is None else round(x, 3)


def _stats(kind, pts, bucketed=False):
    """pts: chronological [(dt, value)] of ONE group. For counters `change` is filled by the caller."""
    vals = [v for _, v in pts]
    if kind == "measurement":
        return {"count": len(vals), "min": _r(min(vals)), "max": _r(max(vals)),
                "mean": _r(sum(vals) / len(vals)), "change": _r(vals[-1] - vals[0])}
    return {"count": len(vals), "min": None, "max": None, "mean": None, "change": None}


def _reference(sensor, start, end, bucket):
    ignored, pts = 0, []
    for t, v in sensor["readings"]:
        dt, val = _parse(t), _num(v)
        if dt is None or val is None:
            ignored += 1
            continue
        if (start is None or dt >= start) and (end is None or dt < end):
            pts.append((dt, val))
    pts.sort(key=lambda p: p[0])
    kind = sensor["kind"]
    out = {"entity_id": sensor["entity_id"], "kind": kind, "unit": sensor["unit"], "ignored": ignored}
    if not pts:
        out.update(count=0, min=None, max=None, mean=None, first=None, last=None, change=None, buckets=[])
        return out
    out.update(_stats(kind, pts), first=_r(pts[0][1]), last=_r(pts[-1][1]))
    incs = [0.0]
    for (_, a), (_, b) in zip(pts, pts[1:]):
        incs.append(b - a if b >= a else b)
    if kind == "counter":
        out["change"] = _r(sum(incs))
    buckets = []
    if bucket in ("hour", "day"):
        groups = {}
        for (dt, v), inc in zip(pts, incs):
            key = dt.replace(minute=0, second=0) if bucket == "hour" else dt.replace(hour=0, minute=0, second=0)
            groups.setdefault(key, []).append((dt, v, inc))
        for key in sorted(groups):
            g = groups[key]
            entry = {"start": _ts(key), **_stats(kind, [(d, v) for d, v, _ in g])}
            if kind == "counter":
                entry["change"] = _r(sum(i for _, _, i in g))
            buckets.append(entry)
    out["buckets"] = buckets
    return out


def _close(a, b):
    if b is None:
        return a is None
    return isinstance(a, (int, float)) and not isinstance(a, bool) and abs(a - b) <= TOL


def evaluate(run):
    rng = random.Random(20261208)
    scen = {}
    exp_total = got_total = hit_total = 0
    flags = {k: True for k in ("stats", "window", "counter", "buckets", "robust", "chart", "errors")}
    base = datetime(2025, 3, 10, 0, 0, 0, tzinfo=timezone.utc)

    def series(n, step_min, lo, hi, jitter=True):
        out, t = [], base
        for _ in range(n):
            t = t + timedelta(minutes=step_min + (rng.randint(-3, 3) if jitter else 0))
            out.append([_ts(t), round(rng.uniform(lo, hi), 2)])
        return out

    def counter(n, step_min, start_value, reset_at=None):
        out, t, v = [], base, start_value
        for i in range(n):
            t = t + timedelta(minutes=step_min)
            v = round(rng.uniform(0.05, 0.4), 3) if reset_at == i else round(v + rng.uniform(0.02, 0.9), 3)
            out.append([_ts(t), v])
        return out

    def compare(name, sensors, params, tags, check_chart=True):
        nonlocal exp_total, got_total, hit_total
        start, end = _parse(params.get("start")) if params.get("start") else None, \
            _parse(params.get("end")) if params.get("end") else None
        bucket = params.get("bucket", "none")
        expected = [_reference(s, start, end, bucket) for s in sensors]
        entry = {"sensoren": len(sensors), "parameter": params}
        n_exp = sum(8 + 6 * len(e["buckets"]) for e in expected)
        exp_total += n_exp
        try:
            res = run(json.dumps({"sensors": sensors}), dict(params))
        except Exception as exc:  # noqa: BLE001
            entry["fehler"] = "Ausnahme: %s: %s" % (type(exc).__name__, str(exc)[:200])
            for t in tags:
                flags[t] = False
            scen[name] = entry
            return None, expected
        if not (isinstance(res, dict) and isinstance(res.get("sensors"), list)
                and len(res["sensors"]) == len(expected) and all(isinstance(x, dict) for x in res["sensors"])):
            entry["fehler"] = "Rueckgabe ohne passende 'sensors'-Liste" + (
                " (error: %s)" % str(res.get("error"))[:150] if isinstance(res, dict) and res.get("error") else "")
            for t in tags:
                flags[t] = False
            scen[name] = entry
            return None, expected
        ok_all, wrong = True, []
        for got, exp in zip(res["sensors"], expected):
            fields = [("count", got.get("count") == exp["count"]), ("ignored", got.get("ignored") == exp["ignored"])]
            fields += [(k, _close(got.get(k), exp[k])) for k in ("min", "max", "mean", "first", "last", "change")]
            gb = got.get("buckets") if isinstance(got.get("buckets"), list) else None
            b_ok = gb is not None and len(gb) == len(exp["buckets"])
            if b_ok:
                for g, e in zip(gb, exp["buckets"]):
                    if not isinstance(g, dict):
                        b_ok = False
                        break
                    fields += [("bucket.start", g.get("start") == e["start"]), ("bucket.count", g.get("count") == e["count"])]
                    fields += [("bucket." + k, _close(g.get(k), e[k])) for k in ("min", "max", "mean", "change")]
            else:
                fields.append(("buckets", False))
            got_total += len(fields)
            hit_total += sum(1 for _, ok in fields if ok)
            bad = [k for k, ok in fields if not ok]
            if bad or got.get("entity_id") != exp["entity_id"]:
                ok_all = False
                wrong.append({exp["entity_id"]: sorted(set(bad))[:8]})
        entry["korrekt"] = ok_all
        if wrong:
            entry["abweichungen"] = wrong[:4]
        for t in tags:
            flags[t] &= ok_all
        if check_chart:
            entry["grafik"] = chart_ok(res, sensors, expected, params)
            flags["chart"] &= entry["grafik"] is True
        scen[name] = entry
        return res, expected

    def chart_ok(res, sensors, expected, params):
        if params.get("chart") is False:
            return True if "chart_svg" not in res else "chart_svg trotz chart=false vorhanden"
        svg = res.get("chart_svg")
        if not isinstance(svg, str):
            return "chart_svg fehlt"
        try:
            root = ET.fromstring(svg)
        except ET.ParseError as exc:
            return "kein wohlgeformtes XML: %s" % str(exc)[:80]
        if root.tag.split("}")[-1] != "svg" or not root.get("width") or not root.get("height"):
            return "Wurzelelement ist kein svg mit width und height"
        text = " ".join(t for t in root.itertext())
        for s, e in zip(sensors, expected):
            if s["name"] not in text:
                return "Name %r fehlt in der Grafik" % s["name"]
            lines = [el for el in root.iter() if el.tag.split("}")[-1] == "polyline" and el.get("data-entity") == s["entity_id"]]
            rects = [el for el in root.iter() if el.tag.split("}")[-1] == "rect" and el.get("data-entity") == s["entity_id"]]
            if s["kind"] == "measurement":
                want = 1 if e["count"] >= 2 else 0
                if len(lines) != want:
                    return "%s: %d polyline statt %d" % (s["entity_id"], len(lines), want)
                if want and len((lines[0].get("points") or "").split()) != e["count"]:
                    return "%s: polyline hat nicht genau count Punkte" % s["entity_id"]
                if want and not all(len(p.split(",")) == 2 and all(_num(c) is not None for c in p.split(","))
                                    for p in lines[0].get("points").split()):
                    return "%s: points nicht in der Form x,y" % s["entity_id"]
            elif len(rects) != len(e["buckets"]):
                return "%s: %d rect statt %d" % (s["entity_id"], len(rects), len(e["buckets"]))
        return True

    temp = {"entity_id": "sensor.wohnzimmer_temperatur", "name": "Wohnzimmer Temperatur", "unit": "°C",
            "kind": "measurement", "readings": series(60, 30, 18.5, 23.5)}
    hum = {"entity_id": "sensor.bad_luftfeuchtigkeit", "name": "Bad Luftfeuchtigkeit", "unit": "%",
           "kind": "measurement", "readings": series(45, 40, 38.0, 82.0)}
    energy = {"entity_id": "sensor.haus_energie", "name": "Haus Energie", "unit": "kWh",
              "kind": "counter", "readings": counter(70, 25, 1520.0)}
    energy_reset = {"entity_id": "sensor.waermepumpe_energie", "name": "Waermepumpe Energie", "unit": "kWh",
                    "kind": "counter", "readings": counter(50, 35, 310.0, reset_at=27)}

    # A: whole range, no buckets
    compare("A_gesamter_zeitraum", [temp, hum, energy], {}, ["stats", "counter"])
    # B: half-open window; a reading exactly at `end` must be excluded, one exactly at `start` included
    t_start, t_end = temp["readings"][10][0], temp["readings"][40][0]
    compare("B_zeitfenster_halboffen", [temp, hum], {"start": t_start, "end": t_end}, ["window", "stats"])
    # C: counter with reset, daily buckets
    compare("C_zaehler_mit_reset_tage", [energy_reset, energy], {"bucket": "day"}, ["counter", "buckets"])
    # D: hourly buckets inside a window, mixed kinds
    compare("D_stunden_im_fenster", [temp, energy],
            {"bucket": "hour", "start": _ts(base + timedelta(hours=5)), "end": _ts(base + timedelta(hours=14))},
            ["buckets", "window"])
    # E: robustness - unsorted, numeric strings, unavailable/unknown, unreadable timestamp
    messy = [list(r) for r in series(30, 45, 15.0, 27.0)]
    messy[3][1] = "unavailable"
    messy[9][1] = "unknown"
    messy[12][1] = str(messy[12][1])
    messy[15][0] = "gestern nachmittag"
    messy[20][1] = None
    rng.shuffle(messy)
    robust = {"entity_id": "sensor.keller_temperatur", "name": "Keller Temperatur", "unit": "°C",
              "kind": "measurement", "readings": messy}
    compare("E_robustheit", [robust], {"bucket": "day"}, ["robust"])
    # F: chart switched off
    compare("F_ohne_grafik", [temp], {"chart": False}, ["stats"])
    # G: empty window -> nulls, and a sensor with a single reading in the window (no polyline)
    single = {"entity_id": "sensor.flur_temperatur", "name": "Flur Temperatur", "unit": "°C",
              "kind": "measurement", "readings": [[_ts(base + timedelta(days=400, minutes=5)), 20.5]]}
    compare("G_leeres_fenster", [temp, single, energy],
            {"start": _ts(base + timedelta(days=400)), "end": _ts(base + timedelta(days=401)), "bucket": "day"},
            ["errors"])

    # H: invalid input never raises and reports an error
    err = {}
    for label, text, params in (("kein_json", "das ist kein json", {}),
                                ("sensors_fehlt", json.dumps({"x": 1}), {}),
                                ("start_nach_end", json.dumps({"sensors": [temp]}),
                                 {"start": _ts(base + timedelta(days=2)), "end": _ts(base + timedelta(days=1))}),
                                ("unbekannter_bucket", json.dumps({"sensors": [temp]}), {"bucket": "woche"})):
        try:
            res = run(text, params)
            err[label] = isinstance(res, dict) and isinstance(res.get("error"), str) and bool(res["error"])
        except Exception as exc:  # noqa: BLE001
            err[label] = "Ausnahme: %s" % type(exc).__name__
    scen["H_fehlereingaben"] = err
    flags["errors"] &= all(v is True for v in err.values())

    precision = hit_total / got_total if got_total else 0.0
    recall = hit_total / exp_total if exp_total else 0.0
    criteria = {
        "K1_statistik_messwerte": flags["stats"],
        "K2_zeitfenster_halboffen": flags["window"],
        "K3_zaehler_verbrauch_und_reset": flags["counter"],
        "K4_abschnitte_stunde_tag": flags["buckets"],
        "K5_robustheit_ignoriert_und_gezaehlt": flags["robust"],
        "K6_grafik_wohlgeformt_und_vollstaendig": flags["chart"],
        "K7_leeres_fenster_und_fehlereingaben": flags["errors"],
    }
    return {
        "benchmark": "ha_history_v1", "passed": all(criteria.values()), "kriterien": criteria,
        "precision": round(precision, 3), "recall": round(recall, 3),
        "zusammenfassung": "Precision %.3f · Recall %.3f ueber %d erwartete Ergebnisfelder in 7 Szenarien "
                           "(synthetische Messreihen)" % (precision, recall, exp_total),
        "toleranzen": "Zahlenwerte duerfen hoechstens 0,002 von der Referenz abweichen; Zaehlungen, "
                      "Zeitstempel und die Struktur der Grafik muessen exakt stimmen.",
        "szenarien": scen,
    }
