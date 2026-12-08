"""
Ersatzmodell bei ausgeschoepftem Kontingent.

FallbackClient kapselt eine GEORDNETE Liste bereits qualifizierter Entwicklungsmodelle. Meldet das
aktive Modell ein ausgeschoepftes Kontingent (Nutzungslimit, HTTP 429, Drosselung), wird derselbe
Aufruf sofort - ohne Wartezeit - an das naechste qualifizierte Modell gegeben. Andere Fehler werden
NICHT durch einen Modellwechsel verdeckt. Jeder Wechsel wird protokolliert; die Zahl der Wechsel ist
begrenzt, ein erschoepftes Modell wird erst nach einer Sperrfrist erneut versucht (kein Pendeln).

Welche Modelle als qualifiziert gelten, legt die Konfiguration fest (Entscheidung von Mission
Control), nicht dieser Code und nicht das Modell.
"""
from __future__ import annotations

import re
import threading
import time

from hermes_cap.llm.client import LLMClient, LLMUnavailable

# Eindeutige Kennzeichen eines ausgeschoepften Kontingents: der HTTP-Status 429 am Anfang der Meldung des
# Adapters oder eine der festen Wendungen. Ein blosses Vorkommen von "quota" o. ae. genuegt NICHT
# (z. B. "invalid quota parameter" ist ein Anfragefehler und darf keinen Modellwechsel ausloesen).
_KONTINGENT = re.compile(
    r"^(HTTP 429\b|Nutzungslimit erreicht|Kontingent ausgeschoepft)"
    r"|\b(usage limit reached|quota exceeded|rate limit exceeded|too many requests|weekly limit reached)\b", re.I)
SPERRFRIST_S = 1800        # so lange gilt ein Modell nach einer Kontingentmeldung als erschoepft
MAX_WECHSEL = 6            # Obergrenze je Client - Schutz vor unkontrolliertem Pendeln


def kontingent_erschoepft(error) -> bool:
    """Adapter koennen die Ausnahme ausdruecklich kennzeichnen (Attribut kontingent); sonst gilt das Muster."""
    flag = getattr(error, "kontingent", None)
    if isinstance(flag, bool):
        return flag
    return bool(_KONTINGENT.search(str(error or "").strip()))


class FallbackClient(LLMClient):
    def __init__(self, clients: list, clock=time.monotonic):
        """clients: [(name, LLMClient), ...] in der von Mission Control festgelegten Reihenfolge."""
        if not clients:
            raise ValueError("mindestens ein Modell erforderlich")
        self.clients = list(clients)
        self._clock = clock
        self._gesperrt_bis = {}            # name -> monotone Zeit
        self._lock = threading.Lock()
        self.wechsel = []                  # [{"von", "nach", "grund", "zweck"}]

    def _verfuegbar(self) -> list:
        now = self._clock()
        return [(n, c) for n, c in self.clients if self._gesperrt_bis.get(n, 0) <= now]

    def status(self) -> dict:
        offen = self._verfuegbar()
        if not offen:
            return {"available": False, "model": None,
                    "reason": "Kontingent aller qualifizierten Modelle ausgeschoepft"}
        st = dict(offen[0][1].status())
        st["ersatzmodelle"] = [n for n, _ in self.clients[1:]]
        return st

    def _naechstes(self, versucht: set, vorher, grund: str, purpose: str):
        """Auswahl und Protokoll unter EINEM Schloss: beruecksichtigt Sperren, die parallele Anfragen eben setzten."""
        with self._lock:
            if vorher is not None:
                self._gesperrt_bis[vorher] = self._clock() + SPERRFRIST_S
            now = self._clock()
            for name, client in self.clients:
                if name in versucht or self._gesperrt_bis.get(name, 0) > now:
                    continue
                if vorher is not None:
                    if len(self.wechsel) >= MAX_WECHSEL:
                        raise LLMUnavailable(f"Obergrenze von {MAX_WECHSEL} Modellwechseln erreicht - {grund}")
                    self.wechsel.append({"von": vorher, "nach": name, "grund": grund[:300], "zweck": purpose})
                return name, client
        return None, None

    def chat(self, system, user, *, purpose, **kw):
        grund, vorher, versucht = "", None, set()
        while True:                         # endet sicher: jedes Modell wird je Anfrage hoechstens einmal versucht
            name, client = self._naechstes(versucht, vorher, grund, purpose)
            if client is None:
                raise LLMUnavailable("Kontingent aller qualifizierten Modelle ausgeschoepft"
                                     + (f" - zuletzt: {grund}" if grund else ""))
            versucht.add(name)
            try:
                return client.chat(system, user, purpose=purpose, **kw)
            except LLMUnavailable as exc:
                if not kontingent_erschoepft(exc):
                    raise                   # kein Kontingentfall: Fehler sichtbar lassen
                grund, vorher = str(exc), name
