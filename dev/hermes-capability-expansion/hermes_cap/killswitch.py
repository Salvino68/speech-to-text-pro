"""
HERMES Capability Expansion — central kill switch (Point 7).

A single mechanism to disable ALL capability execution immediately,
without touching JARVIS 3, Mission Control, or any existing MCP interface.

Activation methods (any one is sufficient):
  1. Environment variable:  HERMES_CAPABILITY_KILLSWITCH=1
  2. Sentinel file:         path returned by KillSwitch.sentinel_path()
                            (default: /etc/hermes/capability_expansion.disabled)
                            or override via HERMES_KILLSWITCH_FILE env var

When active:
  - ApprovalGate.can_execute() returns (False, "HERMES Capability Expansion disabled")
  - No capability code is executed
  - Existing JARVIS 3 functions are unaffected

Rollback / re-enable:
  - Remove the sentinel file, or unset the environment variable
  - No code changes required; no service restart required
"""

import os
from pathlib import Path

_DEFAULT_SENTINEL = Path("/etc/hermes/capability_expansion.disabled")


class KillSwitch:
    """
    Checks whether HERMES Capability Expansion has been centrally disabled.

    Usage:
        ks = KillSwitch()
        if ks.is_active():
            return False, ks.reason()
    """

    def sentinel_path(self) -> Path:
        """Return the sentinel file path (from env or default)."""
        env_path = os.environ.get("HERMES_KILLSWITCH_FILE")
        return Path(env_path) if env_path else _DEFAULT_SENTINEL

    def is_active(self) -> bool:
        """Return True if the kill switch is currently engaged."""
        # Method 1: environment variable
        if os.environ.get("HERMES_CAPABILITY_KILLSWITCH", "").strip() in ("1", "true", "yes"):
            return True
        # Method 2: sentinel file
        if self.sentinel_path().exists():
            return True
        return False

    def reason(self) -> str:
        """Human-readable reason string for log and gate responses."""
        if os.environ.get("HERMES_CAPABILITY_KILLSWITCH", "").strip() in ("1", "true", "yes"):
            return (
                "HERMES Capability Expansion disabled via "
                "HERMES_CAPABILITY_KILLSWITCH environment variable"
            )
        return (
            f"HERMES Capability Expansion disabled via sentinel file "
            f"{self.sentinel_path()}"
        )

    def activate_via_file(self) -> Path:
        """
        Create the sentinel file to engage the kill switch.
        Returns the path of the created file.
        """
        p = self.sentinel_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
        return p

    def deactivate_via_file(self) -> bool:
        """
        Remove the sentinel file to disengage the kill switch.
        Returns True if the file was removed, False if it did not exist.
        """
        p = self.sentinel_path()
        if p.exists():
            p.unlink()
            return True
        return False


# Module-level singleton for use by ApprovalGate
_killswitch = KillSwitch()


def is_capability_expansion_enabled() -> tuple[bool, str]:
    """
    Returns (True, "") if expansion is enabled, (False, reason) if disabled.
    Call this at the start of ApprovalGate.can_execute().
    """
    if _killswitch.is_active():
        return False, _killswitch.reason()
    return True, ""
