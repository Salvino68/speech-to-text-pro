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

_KONTINGENT = re.compile(
    r"\b429\b|quota|kontingent|usage limit|rate.?limit|too many requests|throttl|nutzungslimit"
    r"|limit (reached|exceeded)|insufficient (credit|balance|quota)|weekly limit|session limit", re.I)
SPERRFRIST_S = 1800        # so lange gilt ein Modell nach einer Kontingentmeldung als erschoepft
MAX_WECHSEL = 6            # Obergrenze je Client - Schutz vor unkontrolliertem Pendeln


def kontingent_erschoepft(error: str) -> bool:
    return bool(_KONTINGENT.search(error or ""))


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

    def chat(self, system, user, *, purpose, **kw):
        grund = ""
        vorher = None
        for name, client in self._verfuegbar():
            if vorher is not None:
                with self._lock:
                    if len(self.wechsel) >= MAX_WECHSEL:
                        raise LLMUnavailable(f"Obergrenze von {MAX_WECHSEL} Modellwechseln erreicht - {grund}")
                    self.wechsel.append({"von": vorher, "nach": name, "grund": grund[:300], "zweck": purpose})
            try:
                return client.chat(system, user, purpose=purpose, **kw)
            except LLMUnavailable as exc:
                grund = str(exc)
                if not kontingent_erschoepft(grund):
                    raise                   # kein Kontingentfall: Fehler sichtbar lassen
                with self._lock:
                    self._gesperrt_bis[name] = self._clock() + SPERRFRIST_S
                vorher = name
        raise LLMUnavailable("Kontingent aller qualifizierten Modelle ausgeschoepft"
                             + (f" - zuletzt: {grund}" if grund else ""))
