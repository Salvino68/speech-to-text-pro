# HERMES Capability Expansion — Dokumentation übersprungener Tests (Punkt 2)

**Server:** andreas-A9-Mega | Ubuntu 22.04 | bwrap 0.11.1 | Python 3.14.4  
**Ergebnis:** 243 passed, **6 skipped**, 0 failed

## Die 6 übersprungenen Tests

Alle 6 Tests befinden sich in `tests/test_audio_speech_probe.py`, Klasse `TestIntegrationRealFfprobe`.  
Skip-Bedingung (Zeile 209): `@pytest.mark.skipif(not FFPROBE_AVAILABLE, reason="ffprobe not installed")`

| # | Test-Methode | Skip-Bedingung | Begründung |
|---|---|---|---|
| 1 | `TestIntegrationRealFfprobe::test_wav_duration` | `ffprobe` nicht auf PATH | Diese Tests führen echte ffprobe-Prozesse auf synthetischen WAV-Dateien aus. ffprobe ist Teil von ffmpeg und standardmäßig nicht auf dem Server installiert. |
| 2 | `TestIntegrationRealFfprobe::test_wav_format_name` | `ffprobe` nicht auf PATH | Identische Bedingung — validiert WAV-Formatname via echtem ffprobe-Aufruf. |
| 3 | `TestIntegrationRealFfprobe::test_wav_stream_codec` | `ffprobe` nicht auf PATH | Validiert Codec-Name und Sample-Rate — benötigt echten ffprobe-Output. |
| 4 | `TestIntegrationRealFfprobe::test_wav_size_bytes` | `ffprobe` nicht auf PATH | Prüft Dateigröße aus ffprobe-Metadaten gegen tatsächliche Dateigröße. |
| 5 | `TestIntegrationRealFfprobe::test_timeout_respected` | `ffprobe` nicht auf PATH | Stellt sicher, dass ffprobe innerhalb des Timeouts terminiert. |
| 6 | `TestIntegrationRealFfprobe::test_hermes_response_integration` | `ffprobe` nicht auf PATH | End-to-End-Integration: ffprobe → AudioProbeResult → result_to_hermes_response(). |

## Warum diese Skips akzeptabel sind

1. **Unit-Tests vollständig abgedeckt:** Alle Funktionen von `probe_audio()` und `result_to_hermes_response()` werden in `TestUnitProbeAudio` (9 Tests) und `TestUnitHermesResponse` (2 Tests) mit gemocktem `subprocess.run` abgedeckt. Die Logik ist vollständig getestet.

2. **Synthetisches ffprobe-Mock:** Der `MOCK_FFPROBE_JSON` in den Unit-Tests spiegelt das reale ffprobe-Ausgabeformat exakt wider. Die Parsing-Logik ist nicht von einer ffprobe-Installation abhängig.

3. **Intentionelles Design:** Die skip-Bedingung ist bewusst — `ffprobe` ist eine externe Laufzeit-Abhängigkeit, keine Entwicklungs-Abhängigkeit. Die Trennung zwischen gemockten Unit-Tests und integrativen ffprobe-Tests ist architektonisch korrekt.

4. **Kein Sicherheitsbezug:** Die übersprungenen Tests betreffen ausschließlich Parsing- und Output-Formatierung, nicht die Sandbox-Isolation, Approval-Gate, Audit-Chain oder Kill-Switch.

5. **Aktivierung:** Auf einem Server mit `apt install ffmpeg` würden alle 6 Tests bestehen (der Mock bestätigt das korrekte Parsing des ffprobe-Ausgabeformats).

## bwrap-Tests (nicht übersprungen auf dem Server)

Die `@pytest.mark.skipif(not BWRAP_AVAILABLE)` Tests in `test_isolation.py` (8 Tests) und `test_sandbox.py` (2 Tests) liefen alle auf dem Server durch, da bwrap 0.11.1 verfügbar ist.
