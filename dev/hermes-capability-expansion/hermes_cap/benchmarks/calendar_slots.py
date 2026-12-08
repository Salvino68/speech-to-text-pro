"""
Independent acceptance benchmark: calendar conflicts and free time slots.

Trusted, hand-written code, executed INSIDE the sandbox against the
model-generated capability. The developing model (and Codex) never see this
file - only CONTRACT is part of the requirement. Ground truth comes from the
reference computation below.

Documented quality criteria (all must hold for ``passed``):
  K1  every overlapping pair is reported, none invented (all scenarios)
  K2  free slots are exactly right (all scenarios)
  K3  touching appointments (end == start) are not reported as conflicts
  K4  invalid rows are ignored and counted, no crash
  K5  parameters day_start / day_end / min_minutes are respected
  K6  header-only input returns a dict with empty lists, no exception
precision / recall are computed over all expected items (conflict pairs and
free slots) of all scenarios.
"""

CONTRACT = (
    "Schnittstellenvorgabe: input_text ist eine CSV-Datei mit Kopfzeile 'start,end,title'. start und "
    "end haben das Format YYYY-MM-DDTHH:MM, jeder Termin liegt innerhalb eines Kalendertags. Die Zeilen "
    "sind nicht sortiert. Zeilen mit unlesbaren Zeitangaben, fehlenden Feldern oder end <= start werden "
    "ignoriert und gezaehlt. Parameter (alle optional): 'day_start' (Standard '08:00'), 'day_end' "
    "(Standard '18:00'), 'min_minutes' (Standard 60). Rueckgabe: dict mit 'conflicts' (Liste von dicts "
    "mit 'first' und 'second' = Titel der beiden sich ueberschneidenden Termine, 'first' ist der frueher "
    "beginnende; jedes Paar genau einmal; Termine, die nur aneinandergrenzen, sind KEIN Konflikt), "
    "'free_slots' (Liste von dicts mit 'date' YYYY-MM-DD, 'start' HH:MM, 'end' HH:MM: fuer jeden Tag mit "
    "mindestens einem gueltigen Termin alle Luecken zwischen day_start und day_end, die von keinem Termin "
    "belegt sind und mindestens min_minutes dauern, chronologisch) und 'ignored_rows' (Anzahl ignorierter "
    "Datenzeilen)."
)


def _mins(hhmm):
    return int(hhmm[:2]) * 60 + int(hhmm[3:5])


def _hhmm(m):
    return "%02d:%02d" % (m // 60, m % 60)


def _reference(events, day_start="08:00", day_end="18:00", min_minutes=60):
    """events: list of (date, start_min, end_min, title) - only valid ones."""
    conflicts = set()
    for i, a in enumerate(events):
        for b in events[i + 1:]:
            if a[0] == b[0] and a[1] < b[2] and b[1] < a[2]:
                conflicts.add(frozenset((a[3], b[3])))
    slots = []
    lo, hi = _mins(day_start), _mins(day_end)
    for date in sorted({e[0] for e in events}):
        cur = lo
        for s, e in sorted((e[1], e[2]) for e in events if e[0] == date):
            if s - cur >= min_minutes and s > cur and cur < hi:
                slots.append((date, _hhmm(cur), _hhmm(min(s, hi))))
            cur = max(cur, e)
        if hi - cur >= min_minutes:
            slots.append((date, _hhmm(cur), _hhmm(hi)))
    slots = [s for s in slots if _mins(s[2]) - _mins(s[1]) >= min_minutes]
    return conflicts, slots


def _csv(rows):
    return "start,end,title\n" + "".join("%s,%s,%s\n" % r for r in rows)


def _rows(events):
    return [("%sT%s" % (d, _hhmm(s)), "%sT%s" % (d, _hhmm(e)), t) for d, s, e, t in events]


def evaluate(run):
    scen = {}
    exp_total = got_total = hit_total = 0
    flags = {"conflicts": True, "slots": True, "touching": True, "invalid": True, "params": True}

    def score(name, events, extra_rows=(), params=None, expect_ignored=0, order=None, tag=None):
        nonlocal exp_total, got_total, hit_total
        p = params or {}
        exp_c, exp_s = _reference(events, p.get("day_start", "08:00"), p.get("day_end", "18:00"),
                                  p.get("min_minutes", 60))
        rows = _rows(events) + list(extra_rows)
        if order:
            rows = [rows[i] for i in order if i < len(rows)] + [r for i, r in enumerate(rows) if i not in order]
        entry = {"termine": len(events), "erwartete_konflikte": len(exp_c), "erwartete_luecken": len(exp_s)}
        try:
            res = run(_csv(rows), dict(p))
        except Exception as exc:  # noqa: BLE001
            entry["fehler"] = "Ausnahme: %s: %s" % (type(exc).__name__, str(exc)[:200])
            for k in flags:
                flags[k] = False
            scen[name] = entry
            exp_total += len(exp_c) + len(exp_s)
            return
        ok_shape = (isinstance(res, dict) and isinstance(res.get("conflicts"), list)
                    and isinstance(res.get("free_slots"), list)
                    and all(isinstance(c, dict) for c in res["conflicts"])
                    and all(isinstance(s, dict) for s in res["free_slots"]))
        if not ok_shape:
            entry["fehler"] = "Rueckgabe ohne 'conflicts'/'free_slots'-Listen" + (
                " (error: %s)" % str(res.get("error"))[:150] if isinstance(res, dict) and res.get("error") else "")
            for k in flags:
                flags[k] = False
            scen[name] = entry
            exp_total += len(exp_c) + len(exp_s)
            return
        got_c_list = [frozenset((str(c.get("first")), str(c.get("second")))) for c in res["conflicts"]]
        got_c = set(got_c_list)
        got_s_list = [(str(s.get("date")), str(s.get("start")), str(s.get("end"))) for s in res["free_slots"]]
        c_ok = got_c == exp_c and len(got_c_list) == len(got_c)
        s_ok = got_s_list == exp_s
        entry.update(konflikte_gemeldet=len(got_c_list), konflikte_korrekt=c_ok,
                     luecken_gemeldet=len(got_s_list), luecken_korrekt=s_ok,
                     ignored_rows=res.get("ignored_rows"))
        exp_total += len(exp_c) + len(exp_s)
        got_total += len(got_c_list) + len(got_s_list)
        hit_total += len(got_c & exp_c) + len(set(got_s_list) & set(exp_s))
        flags["conflicts"] &= c_ok
        flags["slots"] &= s_ok
        if tag == "touching":
            flags["touching"] &= c_ok
        if tag == "invalid":
            flags["invalid"] &= (c_ok and s_ok and res.get("ignored_rows") == expect_ignored)
        if tag == "params":
            flags["params"] &= (c_ok and s_ok)
        scen[name] = entry

    d1, d2 = "2025-06-02", "2025-06-03"
    # A: a normal day, one triple overlap (3 pairs) and one simple overlap, unsorted
    score("A_ueberschneidungen", [
        (d1, 540, 600, "Zahnarzt"), (d1, 570, 660, "Teamrunde"), (d1, 585, 630, "Rueckruf Bank"),
        (d1, 780, 840, "Mittagessen"), (d1, 825, 900, "Projektplanung"), (d1, 960, 1020, "Sport"),
    ], order=[4, 0, 5, 2, 1, 3])
    # B: touching appointments only - no conflict
    score("B_aneinandergrenzend", [
        (d1, 480, 540, "Fruehbesprechung"), (d1, 540, 600, "Kundentermin"), (d1, 600, 690, "Workshop"),
        (d1, 900, 960, "Abstimmung"),
    ], tag="touching")
    # C: appointments reaching outside the day window, two dates
    score("C_fensterrand_zwei_tage", [
        (d1, 420, 510, "Fruehschicht"), (d1, 1050, 1140, "Abendtermin"), (d1, 720, 750, "Kurzcall"),
        (d2, 600, 720, "Schulung"), (d2, 690, 780, "Arzt"),
    ])
    # D: invalid rows are ignored and counted
    score("D_ungueltige_zeilen", [
        (d1, 600, 660, "Gueltig eins"), (d1, 840, 900, "Gueltig zwei"),
    ], extra_rows=[("2025-06-02T11:00", "2025-06-02T10:00", "Ende vor Start"),
                   ("kein datum", "2025-06-02T12:00", "Unlesbar"),
                   ("2025-06-02T13:00", "", "Ohne Ende")],
        expect_ignored=3, tag="invalid")
    # E: fully booked day - no free slot
    score("E_ausgebucht", [(d1, 480, 780, "Klausur Vormittag"), (d1, 780, 1080, "Klausur Nachmittag")])
    # F: parameters
    score("F_parameter", [
        (d1, 600, 630, "Call A"), (d1, 675, 720, "Call B"), (d1, 800, 860, "Call C"),
    ], params={"day_start": "09:00", "day_end": "15:00", "min_minutes": 30}, tag="params")
    # G: gaps shorter than min_minutes must not be reported
    score("G_kurze_luecken", [
        (d1, 480, 530, "Block 1"), (d1, 570, 700, "Block 2"), (d1, 745, 1000, "Block 3"),
        (d1, 1030, 1080, "Block 4"),
    ])

    f_entry = {}
    try:
        res = run("start,end,title\n", {})
        f_entry["ok"] = (isinstance(res, dict) and res.get("conflicts") == []
                         and res.get("free_slots") == [])
    except Exception as exc:  # noqa: BLE001
        f_entry = {"ok": False, "fehler": "Ausnahme: %s" % type(exc).__name__}
    scen["H_nur_kopfzeile"] = f_entry

    precision = hit_total / got_total if got_total else 0.0
    recall = hit_total / exp_total if exp_total else 0.0
    criteria = {
        "K1_konflikte_exakt": flags["conflicts"],
        "K2_freie_fenster_exakt": flags["slots"],
        "K3_angrenzend_kein_konflikt": flags["touching"],
        "K4_ungueltige_zeilen_ignoriert_und_gezaehlt": flags["invalid"],
        "K5_parameter_beachtet": flags["params"],
        "K6_nur_kopfzeile_kein_absturz": bool(f_entry.get("ok")),
    }
    return {
        "benchmark": "calendar_slots_v1", "passed": all(criteria.values()), "kriterien": criteria,
        "precision": round(precision, 3), "recall": round(recall, 3),
        "zusammenfassung": "Precision %.3f · Recall %.3f ueber %d erwartete Konflikte/Zeitfenster in 7 Szenarien"
                           % (precision, recall, exp_total),
        "szenarien": scen,
    }
