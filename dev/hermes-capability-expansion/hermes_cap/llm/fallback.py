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

import threading
import time

from hermes_cap.llm.client import LLMClient, LLMUnavailable

SPERRFRIST_S = 1800        # so lange gilt ein Modell nach einer Kontingentmeldung als erschoepft
MAX_WECHSEL = 6            # Obergrenze je Client - Schutz vor unkontrolliertem Pendeln


def kontingent_erschoepft(error) -> bool:
    """Nur die ausdrueckliche Einordnung des Adapters zaehlt (LLMUnavailable.kontingent) - kein Textvergleich."""
    return getattr(error, "kontingent", False) is True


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
        self.vor_versuch = True            # Kennzeichen: chat() nimmt vor_versuch= entgegen (Budget je Versuch)
        for _, c in self.clients[:-1]:     # solange ein Ersatz bereitsteht: Kontingentmeldung sofort weitergeben,
            c.kontingent_sofort = True     # nicht erst auf demselben Modell wiederholen

    def _verfuegbar(self) -> list:
        now = self._clock()
        return [(n, c) for n, c in self.clients if self._gesperrt_bis.get(n, 0) <= now]

    def status(self) -> dict:
        """Das erste tatsaechlich verfuegbare qualifizierte Modell zaehlt - ein erschoepftes oder nicht
        erreichbares Primaermodell verhindert den Ersatzweg nicht schon vor Entwicklungsbeginn."""
        grund = "Kontingent aller qualifizierten Modelle ausgeschoepft"
        for name, client in self._verfuegbar():
            st = dict(client.status())
            if st.get("available"):
                st["ersatzmodelle"] = [n for n, _ in self.clients if n != name]
                return st
            grund = f"{name}: {st.get('reason')}"
        return {"available": False, "model": None, "reason": grund}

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

    def chat(self, system, user, *, purpose, vor_versuch=None, **kw):
        grund, vorher, versucht = "", None, set()
        while True:                         # endet sicher: jedes Modell wird je Anfrage hoechstens einmal versucht
            name, client = self._naechstes(versucht, vorher, grund, purpose)
            if client is None:
                raise LLMUnavailable("Kontingent aller qualifizierten Modelle ausgeschoepft"
                                     + (f" - zuletzt: {grund}" if grund else ""))
            versucht.add(name)
            if vor_versuch:
                vor_versuch()               # Budgetreservierung des Aufrufers VOR dem Versuch (kann abbrechen)
            try:
                return client.chat(system, user, purpose=purpose, **kw)
            except LLMUnavailable as exc:
                if not kontingent_erschoepft(exc):
                    raise                   # kein Kontingentfall: Fehler sichtbar lassen
                grund, vorher = str(exc), name
