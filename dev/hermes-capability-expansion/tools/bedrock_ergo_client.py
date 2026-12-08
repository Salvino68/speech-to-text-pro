"""
Separater ENTWICKLUNGSADAPTER fuer Amazon Ergo 1.0 ueber Amazon Bedrock (Region eu-north-1).

Nur fuer die Capability-Entwicklung und den Modellvergleich - mit synthetischen Auftraegen.
Bewusst getrennt von allem Produktiven:
  * Das produktive JARVIS-Gateway (BEDROCK_EUSC) wird weder benutzt noch veraendert.
  * Der Adapter laeuft nicht ueber den Modell-Koordinator von Mission Control; er laedt kein
    lokales Modell und beruehrt JARVIS nicht.
  * Der API-Schluessel bleibt auf dem Server: Er wird erst im Augenblick des Aufrufs aus der
    geschuetzten Datei gelesen, nur im Authorization-Header verwendet und nie ausgegeben,
    gespeichert, protokolliert oder in Fehlermeldungen uebernommen.
  * Fester Endpunkt eu-north-1; kein Ausweichen auf andere Regionen oder Anbieter.

Vorgaben des Eigentuemers vom 08.12.2026: vorhandene serverseitige Authentifizierung ueber
einen separaten Entwicklungsadapter; keine Schluessel ausgeben, kopieren oder uebertragen.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from hermes_cap.llm.client import LLMClient, LLMResult, LLMUnavailable

KEY_FILE = Path.home() / ".config" / "hermes" / "bedrock-ergo.key"
REGION = "eu-north-1"
ENDPOINT = f"https://bedrock-runtime.{REGION}.amazonaws.com/openai/v1/chat/completions"
# Kennungen, unter denen Ergo je nach Einrichtung erreichbar ist; die erste funktionierende gilt.
MODEL_IDS = ("eu.amazon.ergo-1.0", "global.amazon.ergo-1.0", "amazon.ergo-1.0")
NAME = "bedrock:ergo-1.0"
RETRY_STATUS = (429, 500, 502, 503, 529)
REASONING_HEADROOM = 150000      # zusaetzliche Token fuers Nachdenken (zaehlen bei Bedrock zum Antwortlimit)
MAX_OUTPUT_TOKENS = 200000       # Modellgrenze laut Endpunkt: 1.048.568; hier bewusst begrenzt (Kosten, Frist)


def _key() -> str:
    """Schluessel aus der geschuetzten Datei. Nur fuer den Header; niemals zurueck in Texte."""
    try:
        st = KEY_FILE.stat()
        if st.st_mode & 0o077:
            raise LLMUnavailable("Schluesseldatei ist fuer andere lesbar - Aufruf verweigert")
        raw = KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise LLMUnavailable(f"Schluesseldatei nicht lesbar ({type(exc).__name__})") from None
    for line in raw.splitlines():            # erlaubt: nur der Schluessel, NAME=Schluessel oder export NAME=Schluessel
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        # Nur eine echte Zuweisung (GROSSBUCHSTABEN_NAME=...) wird zerlegt. Ein Schluessel, der selbst "=" enthaelt
        # (Base64-Auffuellung), bleibt unangetastet.
        m = re.fullmatch(r"([A-Z][A-Z0-9_]*)=(.+)", line)
        value = (m.group(2) if m and "_" in m.group(1) else line).strip().strip("'\"")
        if value:
            return value
    raise LLMUnavailable("Schluesseldatei ist leer")


def _clean(text: str, key: str) -> str:
    """Fehlertexte duerfen den Schluessel nie enthalten."""
    return (text or "").replace(key, "[SCHLUESSEL]")[:300]


class BedrockErgoClient(LLMClient):
    """Gleiche Schnittstelle wie LLMClient; kein Fallback auf ein anderes Modell."""

    is_cloud = True

    def __init__(self):                      # kein Koordinator, keine lokale Modellverwaltung
        self._model_id = os.environ.get("HERMES_ERGO_MODEL_ID") or None
        self._effort_ok = True

    def _post(self, body: dict, timeout: float) -> dict:
        key = _key()
        data = json.dumps(body).encode("utf-8")
        last = "unbekannter Fehler"
        for attempt in range(4):
            req = urllib.request.Request(ENDPOINT, data=data, method="POST", headers={
                "Authorization": "Bearer " + key, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = _clean(exc.read().decode("utf-8", "replace"), key)
                last = f"HTTP {exc.code}: {detail}"
                if exc.code == 429 and getattr(self, "kontingent_sofort", False):
                    raise LLMUnavailable(last, kontingent=True) from None    # Ersatzmodell steht bereit: sofort
                if exc.code not in RETRY_STATUS:
                    raise LLMUnavailable(last) from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last = _clean(f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}", key)
            if attempt < 3:
                time.sleep(5 * (attempt + 1))    # Nutzungslimit oder Stoerung: kurz warten, erneut versuchen
        # Einordnung des Adapters: antwortet Bedrock auch nach allen Wiederholungen mit 429 (Drosselung bzw.
        # Kontingent), gilt das Kontingent fuer diesen Auftragsschritt als ausgeschoepft.
        raise LLMUnavailable(last, kontingent=last.startswith("HTTP 429"))

    def _resolve(self) -> str:
        if self._model_id:
            return self._model_id
        errors, erschoepft = [], False
        for mid in MODEL_IDS:
            try:
                self._post({"model": mid, "max_tokens": 8,
                            "messages": [{"role": "user", "content": "Antworte mit: ok"}]}, 60)
                self._model_id = mid
                return mid
            except LLMUnavailable as exc:
                errors.append(f"{mid}: {exc}")
                erschoepft = erschoepft or exc.kontingent
        raise LLMUnavailable("Ergo unter keiner bekannten Kennung erreichbar - " + " | ".join(errors),
                             kontingent=erschoepft)

    def status(self) -> dict:
        try:
            mid = self._resolve()
        except LLMUnavailable as exc:
            return {"available": False, "model": NAME, "reason": str(exc)}
        return {"available": True, "model": NAME, "reason": "",
                "via": f"Entwicklungsadapter Amazon Bedrock {REGION} ({mid})"}

    def chat(self, system, user, *, purpose, think=True, json_format=False, frist_s=900,
             temperature=0.2, max_tokens=8000):
        # Ergo nimmt als Temperatur nur seinen festen Wert 1 an (HTTP 400 bei jedem anderen Wert): der Parameter
        # wird deshalb nicht gesendet. Das ist ein Unterschied zu den anderen Modellen des Vergleichs (0,2).
        # Ergo denkt vor der Antwort nach, und diese Denk-Token zaehlen bei Bedrock zum Antwortlimit. Ohne
        # Zuschlag ist das Budget der Pipeline verbraucht, bevor die eigentliche Antwort beginnt (so geschehen:
        # 16000 von 16000 Token ohne eine Zeile Code). Der Adapter gibt deshalb Raum fuers Nachdenken dazu; die
        # Antwort selbst bleibt am Budget der Pipeline gemessen (abgeschnitten = weiterhin technisches Limit).
        budget = min(int(max_tokens) + REASONING_HEADROOM, MAX_OUTPUT_TOKENS)
        body = {"model": self._resolve(), "max_tokens": budget,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        if not think:
            # Wiederholung nach abgeschnittener Antwort (so geschehen: dreimal 40000 Token Nachdenken ohne Code):
            # volles Budget, und die ausdrueckliche Bitte, nach kurzem Nachdenken sofort zu antworten.
            body["max_tokens"] = MAX_OUTPUT_TOKENS
            body["messages"][0]["content"] = system + ("\n\nWICHTIG: Denke nur kurz nach und gib dann sofort die "
                                                       "vollstaendige Antwort im verlangten Format aus.")
        if not think and self._effort_ok:
            body["reasoning_effort"] = "low"      # die Pipeline bittet bei Wiederholungen um weniger Nachdenken
        started = time.monotonic()
        try:
            resp = self._post(body, min(float(frist_s), 900.0))
        except LLMUnavailable as exc:
            if "reasoning_effort" not in body or "HTTP 400" not in str(exc):
                raise
            self._effort_ok = False               # der Endpunkt kennt den Parameter nicht: ohne ihn wiederholen
            body.pop("reasoning_effort")
            resp = self._post(body, min(float(frist_s), 900.0))
        choice = (resp.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        text = (msg.get("content") or "").strip()
        truncated = choice.get("finish_reason") == "length"
        if not text:
            if truncated:
                text = "(Antwort leer: Token-Limit waehrend des Nachdenkens erreicht)"
            else:
                raise LLMUnavailable("leere Antwort")
        usage = resp.get("usage") or {}
        thinking = msg.get("reasoning_content") or msg.get("reasoning") or ""
        return LLMResult(text, NAME, int(usage.get("prompt_tokens") or 0),
                         int(usage.get("completion_tokens") or 0), time.monotonic() - started,
                         0, len(thinking) if isinstance(thinking, str) else 0, truncated)
