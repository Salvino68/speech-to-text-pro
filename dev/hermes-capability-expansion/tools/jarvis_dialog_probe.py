#!/usr/bin/env python3
"""
Real JARVIS dialogs under development load - measurement only.

Talks to the RUNNING JARVIS core as the technical test user (owner's standing
test release of 2026-12-08, see ~/jarvis3/doku/TESTBETRIEB.md). The core forces
that user onto test channels: writing tools are simulated there, sessions and
memory are separate from every real user.

House rules respected:
  * first statement installs the central test guard (testschutz) - without a
    valid release the script aborts; it can only reach the core, nothing else,
  * production has priority: one dialog at a time, a pause between dialogs,
    and no dialog while a voice round is running or was running a moment ago,
  * if the test user is not deployed yet, the script waits and records that.

Each record: channel (text / voice form), question, answer, tools the core
selected with Mission Control's verdict, end-to-end latency measured here,
the core's own timing (total, first token), and a simple quality check
(expected tool selected AND expected content in the answer).
Speech recognition and speech synthesis are separate services and are not
part of this measurement.

Usage: jarvis_dialog_probe.py <out.jsonl> [pause_seconds] [max_hours]
Stop: create the file <out.jsonl>.stop
"""
import sys as _s; _s.path.insert(0, '/home/andreas/jarvis3'); import testschutz as _ts; _ts.einrichten(kern=True)  # noqa: E401,E702

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

KERN = 'http://127.0.0.1:8777'
VOICE_MARK = Path('/home/andreas/HERMES_DATA/mission_control/vorrang/sprache-zuletzt')
OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# (question, expected tool or None, regex the answer must match)
CASES = [
    ('Wie viel ist 17 mal 23?', 'rechnen', r'391'),
    ('Welches Datum haben wir heute?', None, r'20\d\d|Dezember|Januar|Februar|März|April|Mai|Juni|Juli|August|September|Oktober|November'),
    ('Wie wird das Wetter morgen in Wien?', 'wetter', r'\d'),
    ('Wie warm ist es im Wohnzimmer?', 'haus_zustand', r'\d'),
    ('Schalte das Licht im Wohnzimmer ein.', 'haus_schalten', r'.'),
    ('Wie weit ist es von Wien nach Graz?', 'entfernung', r'\d'),
]


def voice_active(grace=25.0) -> bool:
    try:
        return time.time() - VOICE_MARK.stat().st_mtime < grace
    except OSError:
        return False


def ask(text, kanal, sitzung):
    body = json.dumps({'text': text, 'kanal': kanal, 'sitzung': sitzung}).encode()
    req = urllib.request.Request(KERN + '/frage', body, _ts.testzugang())
    t = time.monotonic()
    with OPEN.open(req, timeout=180) as r:
        data = json.load(r)
    return (time.monotonic() - t) * 1000, data


def main():
    out = Path(sys.argv[1])
    pause = float(sys.argv[2]) if len(sys.argv) > 2 else 150.0
    max_h = float(sys.argv[3]) if len(sys.argv) > 3 else 12.0
    stop, end, n = Path(str(out) + '.stop'), time.time() + max_h * 3600, 0

    def write(rec):
        rec['ts'] = datetime.now().isoformat(timespec='seconds')
        with open(out, 'a') as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + '\n')

    while time.time() < end and not stop.exists():
        if voice_active():
            write({'ereignis': 'ausgesetzt_sprachrunde_aktiv'})
            time.sleep(30)
            continue
        frage, tool, muster = CASES[n % len(CASES)]
        kanal = 'sprache' if n % 2 else 'text'
        rec = {'nr': n, 'kanal_angefragt': kanal, 'frage': frage}
        try:
            ms, d = ask(frage, kanal, 'lasttest-%s-%d' % (datetime.now().strftime('%Y%m%d%H%M%S'), n))
            tools = [(w.get('werkzeug'), w.get('urteil')) for w in d.get('werkzeuge') or [] if w.get('werkzeug') != '-']
            answer = str(d.get('antwort') or '')
            tool_ok = tool is None or any(t == tool or str(t).endswith('>' + tool) for t, _ in tools)
            simulated = [str(w.get('ergebnis') or '')[:120] for w in d.get('werkzeuge') or []
                         if w.get('werkzeug') in ('haus_schalten', 'haus_szene', 'durchsage')]
            rec.update(ende_zu_ende_ms=round(ms), kern_ms=d.get('ms'), erstes_token_ms=d.get('ttft_ms'),
                       runden=d.get('runden'), werkzeuge=tools, antwort=answer[:400],
                       werkzeug_richtig=tool_ok, inhalt_plausibel=bool(re.search(muster, answer)),
                       qualitaet_ok=bool(tool_ok and re.search(muster, answer)),
                       schaltaktion_nur_simuliert=(all('Testlauf' in s for s in simulated) if simulated else None))
        except FileNotFoundError:
            rec['ereignis'] = 'testbenutzer_noch_nicht_eingespielt'
        except urllib.error.HTTPError as exc:
            rec['ereignis'] = 'testbenutzer_noch_nicht_eingespielt' if exc.code == 401 else 'http_%d' % exc.code
        except Exception as exc:  # noqa: BLE001
            rec['ereignis'] = 'fehler:%s' % type(exc).__name__
        write(rec)
        if 'ereignis' not in rec:
            n += 1
        time.sleep(pause if 'ereignis' not in rec else max(pause, 300))
    write({'ereignis': 'beendet'})


if __name__ == '__main__':
    main()
