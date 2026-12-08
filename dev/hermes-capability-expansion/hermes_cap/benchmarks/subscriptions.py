"""
Independent acceptance benchmark: recurring payments in bank transactions.

Trusted, hand-written code, executed INSIDE the sandbox. All data is synthetic.
The developing model (and Codex) never see this file - only CONTRACT.

Documented quality criteria (all must hold for ``passed``):
  K1  recall on recurring payees (scenarios A and C)                 >= 0.90
  K2  precision on reported payees (A and C)                         >= 0.90
  K3  transactions without any recurring payment (B): nothing reported
  K4  interval, typical amount and yearly cost correct (6 % tolerance)
      for every correctly found payee
  K5  total_yearly_cost within 6 % of the truth (A)
  K6  header-only input returns a dict with an empty list, no exception
  K7  income (positive amounts) is never reported; invalid rows do not crash
"""

import random
from datetime import date, timedelta

CONTRACT = (
    "Schnittstellenvorgabe: input_text ist eine CSV-Datei mit Kopfzeile 'date,payee,amount'. date im "
    "Format YYYY-MM-DD, amount als Dezimalzahl mit Punkt; negative Betraege sind Abbuchungen, positive "
    "sind Eingaenge (Gehalt usw.) und werden nie als Abo gemeldet. Schreibweise des Empfaengers kann in "
    "Gross-/Kleinschreibung und Leerzeichen am Rand variieren. Fehlerhafte Zeilen werden ignoriert. "
    "Wiederkehrend ist ein Empfaenger mit mindestens drei Abbuchungen in annaehernd monatlichem Abstand "
    "(etwa 28 bis 33 Tage) und annaehernd gleichem Betrag (Abweichung hoechstens etwa 10 Prozent), oder "
    "mit mindestens zwei Abbuchungen im Abstand von etwa einem Jahr (355 bis 375 Tage) und annaehernd "
    "gleichem Betrag. Unregelmaessige Einkaeufe beim selben Haendler sind KEIN Abo. Rueckgabe: dict mit "
    "'subscriptions' (Liste von dicts mit 'payee', 'interval' ('monthly' oder 'yearly'), 'amount' "
    "(typischer Betrag als positive Zahl) und 'yearly_cost' (monthly: amount mal 12, yearly: amount)) "
    "und 'total_yearly_cost' (Summe aller yearly_cost). Ohne wiederkehrende Zahlungen ist "
    "'subscriptions' eine leere Liste und total_yearly_cost 0."
)


def _monthly(rng, start, months, payee, amount, raise_at=None):
    rows = []
    for m in range(months):
        y, mo = start.year + (start.month - 1 + m) // 12, (start.month - 1 + m) % 12 + 1
        d = date(y, mo, min(start.day, 28)) + timedelta(days=rng.choice((-1, 0, 0, 1)))
        a = amount * (1.05 if raise_at is not None and m >= raise_at else 1.0)
        spelling = rng.choice((payee, payee.upper(), " " + payee + " ", payee.lower()))
        rows.append((d.isoformat(), spelling, -round(a, 2)))
    return rows


def _irregular(rng, start, days, payee, n, lo, hi):
    return [((start + timedelta(days=rng.randrange(days))).isoformat(), payee,
             -round(rng.uniform(lo, hi), 2)) for _ in range(n)]


def _csv(rows):
    return "date,payee,amount\n" + "".join("%s,%s,%s\n" % r for r in rows)


def _close(a, b, tol=0.06):
    return isinstance(a, (int, float)) and not isinstance(a, bool) and abs(a - b) <= tol * abs(b)


def evaluate(run):
    rng = random.Random(55021)
    scen = {}
    tp = fp = truth_total = 0
    details_ok = True
    no_income = True
    total_ok = False

    def score(name, rows, truth, check_total=False):
        """truth: {payee_lower: (interval, amount)}"""
        nonlocal tp, fp, truth_total, details_ok, no_income, total_ok
        rng.shuffle(rows)
        entry = {"buchungen": len(rows), "erwartet": len(truth)}
        try:
            res = run(_csv(rows), {})
        except Exception as exc:  # noqa: BLE001
            entry["fehler"] = "Ausnahme: %s: %s" % (type(exc).__name__, str(exc)[:200])
            scen[name] = entry
            truth_total += len(truth)
            details_ok = False
            return entry
        subs = res.get("subscriptions") if isinstance(res, dict) else None
        if not isinstance(subs, list) or not all(isinstance(s, dict) for s in subs):
            entry["fehler"] = "kein 'subscriptions'-Listenfeld" + (
                " (error: %s)" % str(res.get("error"))[:150] if isinstance(res, dict) and res.get("error") else "")
            scen[name] = entry
            truth_total += len(truth)
            details_ok = False
            return entry
        got = {}
        for s in subs:
            got[str(s.get("payee", "")).strip().lower()] = s
        hits = set(got) & set(truth)
        entry.update(gemeldet=len(got), richtig=len(hits), falsch_positiv=sorted(set(got) - set(truth)),
                     uebersehen=sorted(set(truth) - set(got)))
        tp += len(hits)
        fp += len(set(got) - set(truth))
        truth_total += len(truth)
        if any(k in got for k in ("arbeitgeber gmbh", "finanzamt erstattung")):
            no_income = False
        for k in hits:
            interval, amount = truth[k]
            yearly = amount * 12 if interval == "monthly" else amount
            s = got[k]
            if s.get("interval") != interval or not _close(s.get("amount"), amount) \
                    or not _close(s.get("yearly_cost"), yearly):
                details_ok = False
                entry.setdefault("details_falsch", []).append(k)
        if check_total:
            true_total = sum(a * 12 if i == "monthly" else a for i, a in truth.values())
            total_ok = _close(res.get("total_yearly_cost"), true_total)
            entry["total_yearly_cost"] = res.get("total_yearly_cost")
            entry["total_erwartet"] = round(true_total, 2)
        scen[name] = entry
        return entry

    y0 = date(2024, 1, 5)
    # A: four monthly subscriptions (one with a 5 % price increase), one yearly, noise, income
    rows = (_monthly(rng, date(2024, 1, 3), 14, "Streamflix", 13.99)
            + _monthly(rng, date(2024, 1, 15), 14, "Stadtwerke Strom", 87.00, raise_at=8)
            + _monthly(rng, date(2024, 2, 1), 12, "Fitnessclub Aktiv", 39.90)
            + _monthly(rng, date(2024, 1, 27), 13, "Mobilfunk Blau", 24.99)
            + [("2024-03-11", "Haftpflicht Direkt", -96.40), ("2025-03-12", "Haftpflicht Direkt", -96.40)]
            + _irregular(rng, y0, 400, "Supermarkt Frisch", 45, 12, 140)
            + _irregular(rng, y0, 400, "Tankstelle Nord", 16, 35, 95)
            + _irregular(rng, y0, 400, "Baeckerei Korn", 25, 2, 14)
            + [(r[0], "Arbeitgeber GmbH", 3150.00) for r in _monthly(rng, date(2024, 1, 28), 14, "x", 1)]
            + [("2024-07-19", "Finanzamt Erstattung", 412.50)])
    score("A_abos_mit_rauschen", rows, {
        "streamflix": ("monthly", 13.99), "stadtwerke strom": ("monthly", 89.2),
        "fitnessclub aktiv": ("monthly", 39.90), "mobilfunk blau": ("monthly", 24.99),
        "haftpflicht direkt": ("yearly", 96.40)}, check_total=True)

    # B: no recurring payment at all
    rows = (_irregular(rng, y0, 300, "Supermarkt Frisch", 40, 10, 120)
            + _irregular(rng, y0, 300, "Onlinehandel Paket", 14, 9, 260)
            + _irregular(rng, y0, 300, "Restaurant Sole", 9, 18, 95))
    b = score("B_keine_abos", rows, {})

    # C: traps. Monthly rhythm but wildly different amounts; only two monthly bookings;
    #    one real subscription among them; invalid rows.
    trap = [((date(2024, 1 + m, 10)).isoformat(), "Tankstelle Nord", -a)
            for m, a in enumerate((31.0, 88.5, 47.2, 95.0, 22.9, 70.3, 54.0, 99.9))]
    rows = (trap
            + [("2024-02-04", "Zeitschrift Probe", -9.90), ("2024-03-05", "Zeitschrift Probe", -9.90)]
            + _monthly(rng, date(2024, 1, 20), 9, "Cloudspeicher Plus", 2.99)
            + _irregular(rng, y0, 250, "Supermarkt Frisch", 30, 15, 110)
            + [("kein datum", "Kaputt AG", -5.00), ("2024-05-01", "Ohne Betrag", ""),
               ("2024-13-40", "Falsches Datum", -7.00)])
    c = score("C_fallen_und_fehlerzeilen", rows, {"cloudspeicher plus": ("monthly", 2.99)})

    f_entry = {}
    try:
        res = run("date,payee,amount\n", {})
        f_entry["ok"] = isinstance(res, dict) and res.get("subscriptions") == []
    except Exception as exc:  # noqa: BLE001
        f_entry = {"ok": False, "fehler": "Ausnahme: %s" % type(exc).__name__}
    scen["D_nur_kopfzeile"] = f_entry

    recall = tp / truth_total if truth_total else 0.0
    precision = tp / (tp + fp) if tp + fp else 0.0
    errors = [k for k, v in scen.items() if "fehler" in v]
    criteria = {
        "K1_recall>=0.90": not errors and recall >= 0.90,
        "K2_precision>=0.90": not errors and precision >= 0.90,
        "K3_ohne_abos_keine_meldung": "fehler" not in b and b.get("gemeldet", 99) == 0,
        "K4_intervall_betrag_jahreskosten": not errors and details_ok and tp > 0,
        "K5_gesamtkosten": total_ok,
        "K6_nur_kopfzeile_kein_absturz": bool(f_entry.get("ok")),
        "K7_keine_eingaenge_fehlerzeilen_robust": no_income and "fehler" not in c,
    }
    return {
        "benchmark": "subscriptions_v1", "passed": all(criteria.values()), "kriterien": criteria,
        "precision": round(precision, 3), "recall": round(recall, 3),
        "zusammenfassung": "Precision %.3f · Recall %.3f · %d richtig, %d falsch positiv, %d uebersehen"
                           % (precision, recall, tp, fp, truth_total - tp),
        # Offengelegt, damit Pruefer die Kriterien nachvollziehen koennen (die Daten selbst bleiben verborgen):
        "toleranzen": "K4 und K5 gelten als erfuellt, wenn Betrag, Jahreskosten und Gesamtkosten hoechstens "
                      "6 Prozent vom wahren Wert abweichen (eines der Abos hat eine Preiserhoehung um 5 Prozent; "
                      "der typische Betrag ist deshalb nicht eindeutig). K1/K2: mindestens 0,90.",
        "szenarien": scen,
    }
