# HERMES Capability Expansion – Stand nach der Neuausrichtung

Stand: 08.12.2026, 15:10 CET (Nachtrag unten: Gate 5.4 eingerichtet, Freigabe-Identitaet und Sensorabfrage vorbereitet). Die Architektur ist eingefroren. Entwickelt wird nur noch auf
ausdrücklichen Auftrag des Eigentümers.

## Arbeitsweise (verbindlich)

- Mission Control koordiniert und entscheidet; produktive Installationen brauchen zusätzlich die
  ausdrückliche Zustimmung des Eigentümers.
- Je Auftrag ein Entwicklungsmodell, ein unabhängiger Reviewer (Codex), automatisierte Tests in der
  netzlosen Sandbox, ein Freigabe- und Deployment-Weg.
- Je Auftrag ein festgelegter Umfang und objektive Abnahmekriterien. Nach einem nicht bestandenen
  Review höchstens zwei Korrekturrunden; danach Stopp, Befunde vorlegen, Entscheidung abwarten.
- Keine selbst erzeugten Folgeaufträge, keine Benchmarks, keine Architektur- oder Optimierungsarbeit
  ohne Auftrag, keine Hintergrundprozesse nach Auftragsende. Vorschläge werden nur notiert.
- Keine Änderungen an BIOS, Kernelparametern oder Modellservern ohne separate Freigabe.

## Erreichter Zustand

| Baustein | Zustand |
|---|---|
| Capability Center (Dienst) | läuft unverändert auf `a760f48`, Shadow-Modus aktiv, keine wartenden oder laufenden Aufträge |
| Entwicklungsstand im Repository | Pipeline, Center, Vergleichswerkzeug auf `eedc52d`; 465 Tests bestehen |
| Ergo-Entwicklungsadapter | nutzbar (Bedrock eu-north-1, Schlüssel bleibt auf dem Server); Token-Budget 150.000 Zuschlag, Obergrenze 200.000 |
| Deployment-Gate 5.4 | fertig entwickelt und unabhängig geprüft (Commit `158953b` in `~/jarvis3`), **nicht eingerichtet** |
| Mission-Control-Identität | Einrichtungsskript `betrieb/hermes-mc-identitaet-einrichten` vorbereitet, **nicht ausgeführt** |
| JARVIS 3 | unverändert, Kern läuft |

### Home-Assistant-Sensorabfrage (bereitgehalten für die Abnahme)

- Fähigkeit `sensor.zeitreihen_auswertung` 0.1.0, entwickelt von Ergo, Code-SHA-256
  `a7783dd1ff9404b3ffa1e1cc15199b67862110330c8df19c867c6949d31be962`.
- Ablage: `~/hermes-capability-vergleich-daten/20261208_1348_ereignis2/ha_history/` (isoliertes
  Vergleichsverzeichnis, nicht das Capability Center).
- Abnahme-Benchmark 1,0/1,0 (256 Felder, synthetische Daten), 14 eigene Tests, Codex-Prüfung bestanden.
- Lokal mit echten Messreihen validiert (7 Sensoren, 7.839 Messungen, 4 Fälle): alle Felder gleich
  der Referenzlösung, Grafik in Ordnung. Messwerte haben den Server nicht verlassen.
- Nicht installiert, nicht freigegeben, nicht an JARVIS angebunden.

## Zurückgestellt (nicht freigabefähig, wird nicht weiterverfolgt)

- Pipeline-Erweiterungen: Befundkorrektur durch das Entwicklermodell, Korrekturauftrag,
  Ersatzmodell-Wechsel, Vorabprüfung der Freigabevoraussetzungen, Schutz vor Doppelausführung.
  Vier unabhängige Prüfungen nicht bestanden. Verworfener Stand: `2491a7e`.
- Abo-Erkennung: bei allen vier Modellen nicht vorlagereif.
- Korrigierte Logfile-Analyse (OverflowError, Auftrag `1cfcf6f1`): liegt nur isoliert vor; der Lauf
  nutzte die zurückgestellte Erweiterung und gilt deshalb nicht als regulär geprüft.
- Identitätstrennung und übrige Befunde der Berechtigungsanalyse.
- Messung der JARVIS-Dialoge unter Entwicklungslast (abgebrochen, 16 Messzeilen vorhanden).

## Bestehende Einschränkungen

1. Ohne eingerichtetes Deployment-Gate gibt es keinen geprüften Installationsweg für JARVIS-Code.
2. Ohne öffentlichen Schlüssel von Mission Control lehnt das Center jede Freigabe ab (so gewollt).
   Wie die Signatur ausgelöst wird, ist nicht entschieden.
3. Das Center läuft unter demselben Benutzerkonto wie die Entwicklungsagenten; ein dort hinterlegter
   öffentlicher Schlüssel wäre austauschbar, solange die Identitäten nicht getrennt sind.
4. Die Sensorabfrage rechnet nur auf übergebenen Messreihen. Der lesende Abruf aus Home Assistant
   und die Anbindung an JARVIS fehlen.
5. Die vorlagereife Sensorabfrage liegt nicht als Auftrag im Center vor; für die reguläre Freigabe
   muss sie dort vorliegen.
6. Ergo ist nur über das globale Inferenzprofil erreichbar (Verarbeitung auch außerhalb der EU
   möglich) – ausschließlich für synthetische Daten geeignet.
7. Die Pipeline des Dienstes begrenzt Korrekturrunden über eigene feste Obergrenzen; die neue
   Regel „höchstens zwei Korrekturrunden nach fehlgeschlagenem Review" ist dort nicht eigens
   eingebaut (Review-Scheitern führt zu einer Codex-Finalisierung mit höchstens zwei Versuchen).

## Laufende Entwicklungsprozesse

Keine. Auf dem Server läuft kein Entwicklungs-, Prüf- oder Messprozess; es sind keine Erinnerungen
oder zeitgesteuerten Aufgaben dieser Arbeit mehr eingeplant.

Übrig sind nur ruhende Arbeitsverzeichnisse (kein Prozess): `~/hermes-capability-ergo`,
`-ereignis`, `-korrektur`, `-nachpruefung`, `-vergleich`, die Ergebnisdaten unter
`~/hermes-capability-vergleich-daten/` und Hilfsskripte unter `/tmp/hcx/`.

## Offene Entscheidungen des Eigentümers

1. Deployment-Gate 5.4 einrichten (übergebener Installationsbefehl, einmal als root).
2. Mission-Control-Schlüssel einrichten und den Signaturauslöser festlegen.
3. Auftrag zur Abnahme der Sensorabfrage: Übernahme ins Center und Anbindung an JARVIS.


## Nachtrag 08.12.2026, 15:10 CET

### Deployment-Gate 5.4 – eingerichtet und abgenommen
Aktive Version `20261208-143803-158953b46e2d`, Notfallversion `bestand-20261208-143751`, Urteil EINGESPIELT. Der Server nutzt
dafuer das klassische sudo 1.9.17p2 (per update-alternatives statt sudo-rs). Eine Testanfrage mit nicht abstammendem Commit wurde
abgelehnt (Mindestabstand), nichts installiert.

### Freigabe-Identitaet von Mission Control – vorbereitet, NICHT eingerichtet
- `betrieb/hermes-mc-freigabe-einrichten` (Stand `44bf764`, SHA-256 `865ac4cf8d29eb68c3709bb862c4746172cf608db002f78c95d48702c6191696`),
  Kopie unter `~/hermes-mc-setup/`. Legt Benutzer `hermes-mc`, Ed25519-Schluessel, oeffentlichen Schluessel `/etc/hermes/mc_public_key.hex`,
  root-eigenen Helfer `/usr/local/sbin/hermes-mc-freigabe` und eine sudo-Regel (nur Eigentuemer, nur mit Passwort) an.
- Der Helfer signiert nur nach Terminalbestaetigung (erste 12 Zeichen des Manifest-Hashs). Kein Dienst, kein Hintergrundprozess.
- Unabhaengige Pruefung: Das Skript selbst hat in der dritten Runde keinen offenen Befund. Offen sind zwei Befunde am Uebernahmewerkzeug (unten).
- Grenze: Das Center laeuft unter dem Benutzer andreas; seine Schluesselkonfiguration ist dort aenderbar. Freigaben im Center
  aktivieren nichts (Shadow-Modus), Installationen laufen nur ueber das root-Gate.

### Sensorabfrage fuer JARVIS – Code fertig, NICHT freigabefaehig (Pruefung 3 nicht bestanden), NICHT committet
- Dateien im Arbeitsverzeichnis `~/jarvis3` (uncommitted): `sensor_verlauf.py`, `faehigkeiten/sensor_zeitreihen_auswertung_0_1_0.py`
  (SHA-256 `a7783dd1ff94...`), `test/nachweis_sensor_verlauf.py` und eine Importzeile in `werkzeuge.py`. Produktiv (/opt/jarvis3) nichts davon.
- Ohne Eintrag in `mc_politik.json` ist das Werkzeug fuer niemanden freigegeben (Eigentuemerdatei, nicht geaendert).
- Echtdaten-Pruefung mit Ihrer Home-Assistant-Instanz: 5 Faelle, alle Felder gleich der Referenzloesung.

### Offene Befunde der letzten Pruefung (zwei Korrekturrunden verbraucht, nicht weiter bearbeitet)
1. Uebernahmewerkzeug: Symlink-Wettlauf in der Quelle (hoch, setzt schreibenden Angreifer im Quellverzeichnis voraus): mit O_NOFOLLOW lesen und die gelesenen Bytes pruefen.
2. Uebernahmewerkzeug: feste Zwischendatei `jobs/<id>.tmp` (mittel): exklusiv per mkstemp anlegen.
3. sensor_verlauf: Raumfilter arbeitet auf dem auf 80 Zeichen gekuerzten Namen (mittel, Fehler der letzten Korrektur): mit vollem Namen filtern, nur die Anzeige kuerzen.
Alle drei sind kleine Aenderungen; die Umsetzung braucht Ihre Freigabe fuer eine weitere Runde.

### Laufende Entwicklungsprozesse
Keine. Keine Erinnerungen, keine Hintergrundauftraege. Architektur eingefroren.

## Nachtrag 08.12.2026, 15:20 CET (genehmigte Zusatzrunde)

- JARVIS-Werkzeug `sensor_verlauf`: Abschlusspruefung BESTANDEN, Echtdaten-Pruefung bestanden. Committet in `~/jarvis3` als `3a50ed6`
  (Elternteil = eingespielter Stand `158953b`). NICHT beim Deployment-Gate eingereicht, NICHT installiert, ohne Eintrag in `mc_politik.json` fuer niemanden freigegeben.
- Uebernahmewerkzeug `tools/capability_uebernehmen.py` (HERMES `8ead61c`): Symlink-Wettlauf und Zwischendatei behoben und von der Pruefung bestaetigt.
  Ein verbleibender Befund (mittel, schliesst sicher ab): Pruefsumme der Kopie wird mit anderer Zeilenende-Behandlung gebildet als die Pruefung der Quelle
  (`read_text` vs. `decode`); Code mit CRLF-Zeilenenden wuerde faelschlich abgewiesen. Die Faehigkeit `sensor.zeitreihen_auswertung` enthaelt kein CR, ist also nicht betroffen.
  Nicht korrigiert (Runde verbraucht); Korrektur: Kopie mit `read_bytes().decode()` pruefen.
- Einrichtungsskript der Freigabe-Identitaet unveraendert (SHA-256 `865ac4cf8d29eb68c3709bb862c4746172cf608db002f78c95d48702c6191696`).
- Laufende Entwicklungsprozesse: keine.

## Nachtrag 08.12.2026, 15:45 CET (Installation der Sensorabfrage vorbereitet)

- Erster Installationsversuch (Gate, Commit `18518eed`) wurde sauber zurueckgerollt: das Gate spielt nur seine feste Dateiliste (`DATEIEN`, 14 Dateien) ein; die neue Datei `sensor_verlauf.py` fehlte, der Kern stuerzte beim Import ab. Produktiv unberuehrt.
- Behoben ohne Aenderung am Gate: `sensor_verlauf` und die gepruefte Faehigkeit (SHA-256 `a7783dd1...`) sind in `werkzeuge.py` eingebettet. Kandidat: JARVIS-Commit `15a5c6f81f39c2d798a5fdcb769f2d8a8cea25ec`.
- Isolierte Abnahme (exakt die 14 Dateien, eigener Kern auf Port 18777, synthetische Daten): bestanden; Gegenprobe mit dem gescheiterten Commit scheitert wie erwartet. Unabhaengige Pruefung der Einbettung: bestanden (ein niedriger Hinweis: Sentinel fuer `sys.modules`-Wert `None`, nicht noetig, weil der Eintrag nur hier angelegt wird).
- Installation: ein einziger Befehl des Eigentuemers, fruehestens 16:29 CET (Abkuehlzeit des Gates nach dem Fehlversuch um 15:28:55): `sudo /usr/local/sbin/jarvis3-deploy-gate eigentuemer 15a5c6f81f39c2d798a5fdcb769f2d8a8cea25ec`.
- Freigabe der Faehigkeit im Center durch Mission Control ist erteilt (Shadow-Modus aktiv). Arbeitsregeln fuer alle Agenten: `~/AI_Pipeline/AGENTS.md` §7.
- Laufende Entwicklungsprozesse: keine.

## Abschluss 08.12.2026, 15:50 CET – Architektur eingefroren

- Sensorabfrage **eingespielt**: Gate-Urteil EINGESPIELT um 15:44:26 (Commit `15a5c6f81f39c2d798a5fdcb769f2d8a8cea25ec`, Version `20261208-154425-15a5c6f81f39`), Notfallversion `20261208-143803-158953b46e2d`, Kern gesund.
  Der Eigentuemerweg des Gates unterliegt der Abkuehlzeit nicht (nur der Anfragehelfer).
- Funktionstest ueber den echten Gespraechsweg (Live-Kern, Testkanal, eine lesende Frage): `sensor_verlauf` wurde aufgerufen (Entscheidung erlaubt, 82 ms),
  Auswertung in der Sandbox ohne Fehler, Tagesstatistik fuer das Wohnzimmer, SVG-Grafik unter `~/jarvis3/daten/sensor_grafik/` gespeichert. Alte Version antwortete vorher, sie koenne keinen Verlauf abfragen.
- Bekannte Einschraenkungen: Abschnittsgrenzen in UTC; die Grafik wird nur als Datei abgelegt (kein Versand ueber die Kanaele); nur der Eigentuemer darf das Werkzeug nutzen (mc_politik.json).
- Dateien dieser Arbeit: `~/hermes-mc-setup/` (Identitaetsskript, Pruefunterlagen), `/tmp/hcx/` (Hilfsskripte, fluechtig).
- Laufende Entwicklungsprozesse: keine. Keine Erinnerungen. Weitere Arbeit nur auf ausdruecklichen Auftrag (AGENTS.md §7).
