"""
BwrapRunner — hard-enforced bwrap sandbox with bind-mount allowlist (F-04 fix).

Bind-mount security (F-04):
  - ALLOWED_BIND_RO_PREFIXES: canonical system paths only; no user dirs, no /root, no /home
  - ALLOWED_BIND_RW_PREFIXES: only /tmp and /run/user subtrees
  - All paths are canonicalized via os.path.realpath() before allowlist check
    (resolves symlinks, normalizes .., prevents path traversal)
  - Any path outside the allowlist raises PrivilegeEscalationAttempt immediately
  - workdir (temp dir) is handled separately and always rw inside a /tmp prefix

Network isolation:
  - unshare_net defaults to True; capabilities may not disable it without explicit policy

Resource limits:
  - output size checked before returning
  - timeout enforced by subprocess
"""

import os
import shutil
import subprocess
import tempfile
from typing import Optional

from hermes_cap.registry.schema import (
    BwrapPolicy,
    PrivilegeEscalationAttempt,
    ResourceLimits,
    SandboxRequired,
)


# ── Bind-mount allowlists ─────────────────────────────────────────────────────

ALLOWED_BIND_RO_PREFIXES: frozenset[str] = frozenset({
    "/usr",
    "/lib",
    "/lib64",
    "/lib32",
    "/libx32",
    "/bin",
    "/sbin",
    "/etc/alternatives",
    "/etc/ssl",
    # /proc, /dev, /sys are intentionally excluded: they must never be bind-mounted
    # from the host (that would leak host kernel state / PID namespace info into the
    # sandbox).  bwrap handles them via --proc /proc and --dev /dev.
})

ALLOWED_BIND_RW_PREFIXES: frozenset[str] = frozenset({
    "/tmp",
    "/run/user",
})

# Paths that must never be mounted regardless of policy
DENIED_PATHS: frozenset[str] = frozenset({
    "/root",
    "/home",
    "/etc/passwd",
    "/etc/shadow",
    "/etc/ssh",
    "/var/run/docker.sock",
})

# Minimal system paths always bind-mounted RO so any executable can run.
# These are all within ALLOWED_BIND_RO_PREFIXES; existence is checked at runtime.
MINIMAL_BIND_RO_DEFAULTS: tuple[str, ...] = (
    "/usr", "/bin", "/sbin", "/lib", "/lib64", "/lib32", "/libx32",
    "/etc/alternatives", "/etc/ssl",
)


def _is_under_prefix(canonical: str, prefixes: frozenset[str]) -> bool:
    """Return True if canonical path equals or is a child of any prefix."""
    for prefix in prefixes:
        if canonical == prefix or canonical.startswith(prefix + "/"):
            return True
    return False


def _is_explicitly_denied(canonical: str) -> bool:
    for denied in DENIED_PATHS:
        if canonical == denied or canonical.startswith(denied + "/"):
            return True
    return False


def validate_bind_path(path: str, rw: bool = False) -> str:
    """
    Validate and canonicalize a bind-mount path.

    Steps:
      1. Resolve all symlinks and normalize (os.path.realpath)
      2. Check against explicit deny list
      3. Check against allowed prefixes (ro or rw)

    Returns the canonical path if valid.
    Raises PrivilegeEscalationAttempt if path is not allowed.
    """
    try:
        canonical = os.path.realpath(path)
    except (OSError, ValueError) as exc:
        raise PrivilegeEscalationAttempt(
            f"Cannot resolve bind path {path!r}: {exc}"
        ) from exc

    if _is_explicitly_denied(canonical):
        raise PrivilegeEscalationAttempt(
            f"Bind path {path!r} (resolved: {canonical!r}) is explicitly denied. "
            "Sensitive system directories may not be mounted into the sandbox."
        )

    allowed_prefixes = ALLOWED_BIND_RW_PREFIXES if rw else ALLOWED_BIND_RO_PREFIXES
    if not _is_under_prefix(canonical, allowed_prefixes):
        raise PrivilegeEscalationAttempt(
            f"Bind {'rw' if rw else 'ro'} path {path!r} (resolved: {canonical!r}) "
            f"is not in the allowlist. "
            f"Allowed prefixes: {sorted(allowed_prefixes)}"
        )

    return canonical


class BwrapRunner:
    """
    Hard-enforced bwrap (bubblewrap) sandbox.

    Security invariants:
    - run() raises SandboxRequired when bwrap is not installed.
    - There is NO fallback to unsandboxed execution — ever.
    - All bind-mount paths are allowlist-validated and symlink-resolved.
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

        # Minimal /proc and /dev (always allowed, controlled by bwrap itself)
        args += ["--proc", "/proc", "--dev", "/dev"]

        # Fresh writable tmpfs at /tmp so commands can write there freely.
        # The workdir bind-mount (applied below) overlays the specific workdir path.
        args += ["--tmpfs", "/tmp"]

        # Minimal system paths always present so any executable can run.
        # Symlinks (e.g. /bin -> usr/bin on Ubuntu 22+) are recreated with --symlink
        # so they work inside the sandbox; real directories use --ro-bind.
        seen_ro: set[str] = set()
        for path in MINIMAL_BIND_RO_DEFAULTS:
            try:
                if not os.path.exists(path) and not os.path.islink(path):
                    continue  # path not on this system; skip
                if os.path.islink(path):
                    target = os.readlink(path)
                    args += ["--symlink", target, path]
                else:
                    validated = validate_bind_path(path, rw=False)
                    if validated not in seen_ro:
                        args += ["--ro-bind", validated, validated]
                        seen_ro.add(validated)
            except Exception:
                pass

        # Additional read-only bind mounts from policy — validated against allowlist
        for path in policy.bind_ro:
            validated = validate_bind_path(path, rw=False)
            if validated not in seen_ro and os.path.exists(validated):
                args += ["--ro-bind", validated, validated]
                seen_ro.add(validated)

        # workdir is always rw (it's a fresh tempdir under /tmp — allowed)
        workdir_canonical = os.path.realpath(workdir)
        args += ["--bind", workdir_canonical, workdir_canonical]

        # Additional rw bind mounts — validated against rw allowlist
        for path in policy.bind_rw:
            validated = validate_bind_path(path, rw=True)
            if validated != workdir_canonical and os.path.exists(validated):
                args += ["--bind", validated, validated]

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

        args += ["--chdir", workdir_canonical]
        args += ["--"] + cmd_args
        return args

    def run(
        self,
        policy: BwrapPolicy,
        cmd_args: list[str],
        resource_limits: ResourceLimits,
        env: Optional[dict] = None,
        workdir: Optional[str] = None,
        enforce_rlimits: bool = False,
    ) -> dict:
        """
        Run cmd_args inside a bwrap sandbox.

        enforce_rlimits=True additionally applies kernel resource limits
        (CPU seconds, address space, file size) from resource_limits to the
        sandboxed process tree. Used for model-generated code.

        Returns: {"stdout": str, "stderr": str, "returncode": int}

        Raises:
            SandboxRequired             — bwrap not installed; NO fallback
            PrivilegeEscalationAttempt  — bind path outside allowlist
            subprocess.TimeoutExpired   — timeout_seconds exceeded
            ValueError                  — output exceeds max_output_bytes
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
            # Validate workdir is within /tmp (always safe)
            workdir_real = os.path.realpath(effective_workdir)
            if not workdir_real.startswith("/tmp/"):
                raise PrivilegeEscalationAttempt(
                    f"workdir {effective_workdir!r} resolved to {workdir_real!r} "
                    "which is outside /tmp"
                )

            bwrap_args = self._build_bwrap_args(policy, cmd_args, effective_workdir, bwrap_path)

            safe_env: dict[str, str] = {"PATH": "/usr/local/bin:/usr/bin:/bin"}
            if env:
                safe_env.update(env)

            if enforce_rlimits:
                return self._run_limited(bwrap_args, resource_limits, safe_env, effective_workdir)

            result = subprocess.run(
                bwrap_args,
                capture_output=True,
                text=True,
                errors="replace",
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

    @staticmethod
    def _run_limited(bwrap_args, limits: ResourceLimits, env: dict, cwd: str) -> dict:
        """
        Run with kernel limits for model-generated code:
          * rlimits: CPU seconds, address space, file size (also bounds stdout/stderr,
            which go to files instead of being buffered in the service process),
          * if available, a transient systemd scope limiting the whole process
            tree (tasks, memory) — rlimits alone are per process.
        """
        cpu = max(1, int(limits.max_cpu_seconds))
        mem = int(limits.max_memory_mb) * 1024 * 1024
        cap_bytes = int(limits.max_output_bytes)

        def preexec():  # runs in the child before exec; limits are inherited
            import resource
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
            resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
            resource.setrlimit(resource.RLIMIT_FSIZE, (cap_bytes, cap_bytes))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        cmd = list(bwrap_args)
        systemd_run = shutil.which("systemd-run")
        if systemd_run and os.environ.get("XDG_RUNTIME_DIR") and not os.environ.get("HERMES_NO_SCOPE"):
            cmd = [systemd_run, "--user", "--scope", "--quiet", "--collect",
                   "-p", "TasksMax=64", "-p", f"MemoryMax={int(limits.max_memory_mb)}M",
                   "-p", "MemorySwapMax=0", "--"] + cmd
            env = {**env, "XDG_RUNTIME_DIR": os.environ["XDG_RUNTIME_DIR"]}
            if os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
                env["DBUS_SESSION_BUS_ADDRESS"] = os.environ["DBUS_SESSION_BUS_ADDRESS"]
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(cmd, stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                                    env=env, cwd=cwd, preexec_fn=preexec, start_new_session=True)
            try:
                proc.wait(timeout=limits.timeout_seconds)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, 9)
                except OSError:
                    proc.kill()
                proc.wait()
                raise
            if out.tell() + err.tell() >= cap_bytes:
                raise ValueError(f"output reached the limit of {cap_bytes} bytes")
            out.seek(0)
            err.seek(0)
            return {
                "stdout": out.read().decode("utf-8", "replace"),
                "stderr": err.read().decode("utf-8", "replace"),
                "returncode": proc.returncode,
            }
