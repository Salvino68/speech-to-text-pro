"""
HERMES Capability Expansion — central kill switch + shadow mode (Pilot Phase).

Kill switch: immediately disables ALL capability execution without any code change.
Shadow mode: capability development pipeline runs fully, but can_execute() always
             returns False. MC retains exclusive activation authority.

Kill switch activation (any one is sufficient):
  1. Environment variable:  HERMES_CAPABILITY_KILLSWITCH=1  (also: true, yes)
  2. Sentinel file:         /etc/hermes/capability_expansion.disabled
                            (override via HERMES_KILLSWITCH_FILE env var)

Shadow mode activation:
  - Environment variable:  HERMES_SHADOW_MODE=1  (also: true, yes)
  - Effect: HERMES develops capabilities up to PENDING_REVIEW; execution blocked.

Rollback / re-enable:
  - Remove the sentinel file, or unset the environment variable.
  - No code changes, no service restart required.

Security note (Codex LOW finding — fixed):
  Sentinel file check uses os.path.lexists() instead of Path.exists() so that
  a broken symlink (attacker replaces file with symlink to nonexistent path)
  still engages the kill switch.  Requires root access to /etc/hermes/ to exploit.
"""

import os
from pathlib import Path

_DEFAULT_SENTINEL = Path("/etc/hermes/capability_expansion.disabled")

_TRUTHY = frozenset(("1", "true", "yes"))


class KillSwitch:
    """
    Checks whether HERMES Capability Expansion has been centrally disabled
    or placed into shadow (development-only) mode.
    """

    def sentinel_path(self) -> Path:
        env_path = os.environ.get("HERMES_KILLSWITCH_FILE")
        return Path(env_path) if env_path else _DEFAULT_SENTINEL

    def _sentinel_present(self) -> bool:
        # lexists returns True for broken symlinks — prevents bypass via dangling symlink.
        return os.path.lexists(str(self.sentinel_path()))

    def is_active(self) -> bool:
        """Return True if the kill switch is currently engaged."""
        if os.environ.get("HERMES_CAPABILITY_KILLSWITCH", "").strip().lower() in _TRUTHY:
            return True
        return self._sentinel_present()

    def reason(self) -> str:
        if os.environ.get("HERMES_CAPABILITY_KILLSWITCH", "").strip().lower() in _TRUTHY:
            return (
                "HERMES Capability Expansion disabled via "
                "HERMES_CAPABILITY_KILLSWITCH environment variable"
            )
        return (
            f"HERMES Capability Expansion disabled via sentinel file "
            f"{self.sentinel_path()}"
        )

    def is_shadow_mode_active(self) -> bool:
        """Return True when shadow mode is engaged (development on, execution off)."""
        return os.environ.get("HERMES_SHADOW_MODE", "").strip().lower() in _TRUTHY

    def shadow_mode_reason(self) -> str:
        return (
            "HERMES Shadow Mode active: capability development pipeline enabled, "
            "production execution blocked. "
            "Mission Control approval and explicit activation required."
        )

    def activate_via_file(self) -> Path:
        """Create the sentinel file to engage the kill switch."""
        p = self.sentinel_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.touch()
        return p

    def deactivate_via_file(self) -> bool:
        """Remove the sentinel file to disengage the kill switch."""
        p = self.sentinel_path()
        if os.path.lexists(str(p)):
            p.unlink()
            return True
        return False


# Module-level singleton
_killswitch = KillSwitch()


def is_capability_expansion_enabled() -> tuple[bool, str]:
    """Returns (True, "") if expansion is enabled, (False, reason) if kill switch active."""
    if _killswitch.is_active():
        return False, _killswitch.reason()
    return True, ""


def is_shadow_mode_enabled() -> tuple[bool, str]:
    """Returns (True, reason) if shadow mode is active, (False, "") otherwise."""
    if _killswitch.is_shadow_mode_active():
        return True, _killswitch.shadow_mode_reason()
    return False, ""
