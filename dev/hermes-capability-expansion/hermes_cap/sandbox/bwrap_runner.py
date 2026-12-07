import os
import shutil
import subprocess
import tempfile
from typing import Optional

from hermes_cap.registry.schema import BwrapPolicy, ResourceLimits, SandboxRequired


class BwrapRunner:
    """
    Hard-enforced bwrap (bubblewrap) sandbox.

    Security invariants:
    - run() raises SandboxRequired when bwrap is not installed.
    - There is NO fallback to unsandboxed execution — ever.
    - Network is unshared by default; policy.unshare_net cannot be False
      without explicit MC-approved capability definition.
    - All command args are passed as a list (no shell=True — prevents injection).
    - Environment is an allowlist (safe_env), not inherited from parent.
    """

    BWRAP_BINARY = "bwrap"

    @classmethod
    def is_available(cls) -> bool:
        return shutil.which(cls.BWRAP_BINARY) is not None

    def _build_bwrap_args(
        self,
        policy: BwrapPolicy,
        cmd_args: list[str],
        workdir: str,
        bwrap_path: str,
    ) -> list[str]:
        args = [bwrap_path]

        # Minimal /proc and /dev
        args += ["--proc", "/proc", "--dev", "/dev"]

        # Read-only bind mounts
        for path in policy.bind_ro:
            if os.path.exists(path):
                args += ["--ro-bind", path, path]

        # Read-write bind mounts (workdir is always rw)
        args += ["--bind", workdir, workdir]
        for path in policy.bind_rw:
            if path != workdir and os.path.exists(path):
                args += ["--bind", path, path]

        # Namespace isolation
        if policy.unshare_net:
            args.append("--unshare-net")
        if policy.unshare_pid:
            args.append("--unshare-pid")
        if policy.unshare_ipc:
            args.append("--unshare-ipc")
        if policy.new_session:
            args.append("--new-session")
        if policy.die_with_parent:
            args.append("--die-with-parent")

        args += ["--chdir", workdir]
        args += ["--"] + cmd_args
        return args

    def run(
        self,
        policy: BwrapPolicy,
        cmd_args: list[str],
        resource_limits: ResourceLimits,
        env: Optional[dict] = None,
        workdir: Optional[str] = None,
    ) -> dict:
        """
        Run cmd_args inside a bwrap sandbox.

        Returns: {"stdout": str, "stderr": str, "returncode": int}

        Raises:
            SandboxRequired      — bwrap not installed; NO fallback
            subprocess.TimeoutExpired — timeout_seconds exceeded
            ValueError           — output exceeds max_output_bytes
        """
        bwrap_path = shutil.which(self.BWRAP_BINARY)
        if not bwrap_path:
            raise SandboxRequired(
                "bwrap (bubblewrap) is required but not installed. "
                "Install with: apt install bubblewrap. "
                "CLI-Anything execution is BLOCKED without sandbox. "
                "No fallback to unsandboxed execution exists or will be added."
            )

        with tempfile.TemporaryDirectory(prefix="hermes_cap_bwrap_") as tmpdir:
            effective_workdir = workdir or tmpdir
            bwrap_args = self._build_bwrap_args(policy, cmd_args, effective_workdir, bwrap_path)

            # Allowlist env: start with minimal PATH, add caller's explicit vars
            safe_env: dict[str, str] = {"PATH": "/usr/local/bin:/usr/bin:/bin"}
            if env:
                safe_env.update(env)

            result = subprocess.run(
                bwrap_args,
                capture_output=True,
                text=True,
                timeout=resource_limits.timeout_seconds,
                env=safe_env,
                cwd=effective_workdir,
            )

            total_output = len(result.stdout.encode()) + len(result.stderr.encode())
            if total_output > resource_limits.max_output_bytes:
                raise ValueError(
                    f"output size {total_output} bytes exceeds limit "
                    f"{resource_limits.max_output_bytes} bytes"
                )

            return {
                "stdout": result.stdout,
                "stderr": result.stderr,
                "returncode": result.returncode,
            }
