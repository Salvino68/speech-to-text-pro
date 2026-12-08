# HERMES Capability Expansion – Stand nach der Neuausrichtung

Stand: 08.12.2026, 14:30 CET. Die Architektur ist eingefroren. Entwickelt wird nur noch auf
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
