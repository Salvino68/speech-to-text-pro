"""
LLM access for the Capability Expansion — via the EXISTING HERMES model
infrastructure only.

This module does not talk to a model server on its own and holds no API key,
model name or router of its own. It loads Mission Control's
``model_coordinator`` and uses its ``hintergrund_chat``:

  * the model is whatever Mission Control defines as HERMES main model,
  * load parameters are Mission Control's (no reload of the warm model),
  * the request is a background request: it yields to JARVIS voice and to
    interactive requests and resumes afterwards (JARVIS is never impaired).

If the coordinator or the model is not available, ``LLMUnavailable`` is
raised. There is deliberately NO rule-based or template fallback: a job
without a model is blocked and reported as blocked.
"""

import importlib.util
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

DEFAULT_COORDINATOR = "/home/andreas/AI_Pipeline/scripts/mission_control/model_coordinator.py"


class LLMUnavailable(RuntimeError):
    """No usable model — the caller must block the job, never fall back."""

    def __init__(self, *args, kontingent: bool = False):
        super().__init__(*args)
        # Vom ADAPTER gesetzte Einordnung: das Kontingent dieses Modells ist ausgeschoepft. Nur diese
        # ausdrueckliche Kennzeichnung erlaubt den Wechsel auf ein Ersatzmodell (kein Raten aus Fehlertexten).
        self.kontingent = bool(kontingent)


@dataclass
class LLMResult:
    text: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    duration_s: float
    interruptions: int
    thinking_chars: int
    truncated: bool = False

    def evidence(self) -> dict:
        return {
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "duration_s": round(self.duration_s, 1),
            "jarvis_interruptions": self.interruptions,
            "thinking_chars": self.thinking_chars,
            "truncated": self.truncated,
        }


class LLMClient:
    """Thin adapter around Mission Control's model coordinator."""

    def __init__(self, coordinator_path: Optional[str] = None):
        self.coordinator_path = Path(
            coordinator_path
            or os.environ.get("HERMES_MODEL_COORDINATOR")
            or DEFAULT_COORDINATOR
        )
        self._mc = None
        self._lock = threading.Lock()

    def _coordinator(self):
        with self._lock:
            if self._mc is not None:
                return self._mc
            if not self.coordinator_path.is_file():
                raise LLMUnavailable(
                    f"Mission-Control-Modellkoordinator nicht gefunden: {self.coordinator_path}"
                )
            try:
                spec = importlib.util.spec_from_file_location(
                    "_hermes_model_coordinator", self.coordinator_path
                )
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
            except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                raise LLMUnavailable(
                    f"Modellkoordinator konnte nicht geladen werden: {type(exc).__name__}: {exc}"
                ) from exc
            for attr in ("hintergrund_chat", "HERMES_MODELL", "lade_optionen", "INSTANZEN"):
                if not hasattr(mod, attr):
                    raise LLMUnavailable(f"Modellkoordinator ohne erwartete Schnittstelle {attr!r}")
            self._mc = mod
            return mod

    @property
    def model_name(self) -> str:
        return self._coordinator().HERMES_MODELL

    def status(self) -> dict:
        """Real availability check (coordinator loadable, model installed)."""
        try:
            mc = self._coordinator()
        except LLMUnavailable as exc:
            return {"available": False, "model": None, "reason": str(exc)}
        try:
            tags = mc._req(mc.INSTANZEN["hermes"], "/api/tags", timeout=5)
            names = {m.get("name") for m in tags.get("models", [])}
        except Exception as exc:  # noqa: BLE001
            return {"available": False, "model": mc.HERMES_MODELL,
                    "reason": f"Modellserver nicht erreichbar: {type(exc).__name__}: {exc}"}
        if mc.HERMES_MODELL not in names:
            return {"available": False, "model": mc.HERMES_MODELL,
                    "reason": f"Modell {mc.HERMES_MODELL} ist auf dem Modellserver nicht installiert"}
        return {"available": True, "model": mc.HERMES_MODELL, "reason": "",
                "via": "mission_control.model_coordinator.hintergrund_chat"}

    def chat(
        self,
        system: str,
        user: str,
        *,
        purpose: str,
        think: bool = True,
        json_format: bool = False,
        frist_s: float = 900,
        temperature: float = 0.2,
        max_tokens: int = 8000,
    ) -> LLMResult:
        mc = self._coordinator()
        body = {
            "model": mc.HERMES_MODELL,
            "think": bool(think),
            "keep_alive": getattr(mc, "WARM_KEEP_ALIVE", "3m"),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "options": mc.lade_optionen(
                mc.HERMES_MODELL, temperature=temperature, num_predict=max_tokens
            ),
        }
        if json_format:
            body["format"] = "json"
        started = time.monotonic()
        try:
            resp = mc.hintergrund_chat(
                body, quelle=f"capability_center:{purpose}", timeout=frist_s, frist_s=frist_s
            )
        except TimeoutError as exc:
            raise LLMUnavailable(
                f"Modellanfrage zurueckgestellt oder Frist abgelaufen ({exc}). "
                "JARVIS und interaktive Anfragen haben Vorrang."
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise LLMUnavailable(f"Modellanfrage fehlgeschlagen: {type(exc).__name__}: {exc}") from exc
        msg = resp.get("message") or {}
        text = (msg.get("content") or "").strip()
        if not text:
            if resp.get("done_reason") == "length":
                text = "(Antwort leer: Token-Limit waehrend des Nachdenkens erreicht)"
            else:
                raise LLMUnavailable("Modell lieferte eine leere Antwort")
        return LLMResult(
            text=text,
            model=resp.get("model") or mc.HERMES_MODELL,
            prompt_tokens=int(resp.get("prompt_eval_count") or 0),
            completion_tokens=int(resp.get("eval_count") or 0),
            duration_s=time.monotonic() - started,
            interruptions=int(resp.get("hermes_unterbrechungen") or 0),
            thinking_chars=len(msg.get("thinking") or ""),
            truncated=resp.get("done_reason") == "length",
        )
