# HERMES Capability Center (v4)

Entwicklungszentrum der HERMES Capability Expansion — DEV, Shadow-Modus.
Tailscale: http://100.108.47.99:9090/ · Dienst: `hermes-capability-center.service` (systemd --user)

## Was der Dienst tut

`server.py` ist nur die HTTP-Schicht. Die Entwicklung läuft in
`hermes_cap/autonomy/pipeline.py`:

1. Kill Switch, feste Sicherheitsregeln, Modell- und Sandbox-Verfügbarkeit prüfen
2. Anforderung durch das HERMES-Hauptmodell analysieren (Verständnis, Lücke, Entwurf)
3. Code durch das Modell schreiben lassen
4. Tests in einer getrennten Modellanfrage ohne Kenntnis des Codes schreiben lassen
5. Statische Sicherheitsprüfung (AST), Aussagekraft der Tests gegen Leerimplementierungen
6. Tests in bwrap ausführen, Fehler vom Modell anhand der echten Ausgabe korrigieren lassen
7. optional: handgeschriebener Abnahme-Benchmark (`hermes_cap/benchmarks/`)
8. Versionieren (`data/center/capabilities/<id>/<version>/`, eigenes Git-Repo), Status DRAFT
9. Unabhängige Prüfung durch Codex (`codex exec --sandbox read-only`)
10. Erst danach PENDING_REVIEW — Freigabe nur mit gültiger Ed25519-Signatur von Mission Control

Es gibt keinen Ersatzpfad: ohne Modell, ohne Sandbox oder ohne Codex-Prüfung wird der
Auftrag blockiert und der Grund angezeigt.

## Anbindungen (vorhandene Infrastruktur)

| Zweck | Anbindung | Konfiguration |
|---|---|---|
| KI-Modell | Mission Control `model_coordinator.hintergrund_chat` (Hauptmodell, weicht JARVIS) | `HERMES_MODEL_COORDINATOR` (Pfad, optional) |
| Sandbox | `hermes_cap.sandbox.BwrapRunner` | – |
| Prüfer | Codex CLI | `HERMES_CODEX_BIN` (optional) |
| Freigabe | Öffentlicher MC-Schlüssel | `HERMES_MC_PUBLIC_KEY` (64 Hex) oder `HERMES_MC_PUBLIC_KEY_FILE` |
| Daten | Jobs, Register, Audit, Artefakte | `HERMES_CAP_DATA` (Standard `data/center`) |

Der private Signaturschlüssel liegt ausschließlich bei Mission Control und wird von
diesem Dienst nie gelesen. Ohne hinterlegten öffentlichen Schlüssel wird jede Freigabe
abgelehnt. Signiert wird `cap_id|version|approved_at|manifest_hash`; der Manifest-Hash
enthält den SHA-256 des Codes.

## Betrieb

```bash
systemctl --user restart hermes-capability-center.service
journalctl --user -u hermes-capability-center.service -n 20
python3 -m pytest -q          # im Verzeichnis dev/hermes-capability-expansion
```

Kill Switch: `HERMES_CAPABILITY_KILLSWITCH=1` oder Datei `/etc/hermes/capability_expansion.disabled`.
Rollback: `git checkout <commit>` im Installationsverzeichnis und Dienst neu starten;
`data/center` bleibt unberührt.
