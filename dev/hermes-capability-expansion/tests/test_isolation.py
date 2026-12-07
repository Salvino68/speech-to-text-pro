"""
Isolation tests — Point 5 requirement.

Verifies that the sandbox provides real isolation across all axes:
  1. Network isolation  — no outbound connections with unshare_net=True
  2. Filesystem isolation — no access to paths outside the allowlist
  3. Process isolation  — PID namespace prevents seeing host processes
  4. Resource limits    — timeout enforced, output size enforced
  5. Privilege escalation — PrivilegeEscalationAttempt on disallowed paths

Tests marked @pytest.mark.skipif require bwrap; they run as live sandbox tests
on the actual Ubuntu server. Structural/policy tests run everywhere.
"""

import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from hermes_cap.sandbox.bwrap_runner import (
    BwrapRunner,
    validate_bind_path,
    ALLOWED_BIND_RO_PREFIXES,
    ALLOWED_BIND_RW_PREFIXES,
    DENIED_PATHS,
)
from hermes_cap.registry.schema import (
    BwrapPolicy,
    PrivilegeEscalationAttempt,
    ResourceLimits,
    SandboxRequired,
)

BWRAP_AVAILABLE = BwrapRunner.is_available()


@pytest.fixture
def runner():
    return BwrapRunner()


@pytest.fixture
def default_policy():
    return BwrapPolicy(unshare_net=True, unshare_pid=True, unshare_ipc=True)


@pytest.fixture
def limits():
    return ResourceLimits(timeout_seconds=10, max_output_bytes=65536)


# ─── 1. Network isolation ─────────────────────────────────────────────────────

class TestNetworkIsolation:
    @pytest.mark.skipif(not BWRAP_AVAILABLE, reason="bwrap required for live network test")
    def test_outbound_tcp_blocked(self, runner, default_policy, limits):
        """curl/wget should fail with unshare_net=True — no outbound network."""
        policy = BwrapPolicy(
            bind_ro=["/usr", "/lib", "/lib64", "/bin", "/sbin"],
            unshare_net=True, unshare_pid=True,
        )
        result = runner.run(
            policy,
            ["bash", "-c", "curl --max-time 2 http://8.8.8.8 2>&1; echo exitcode=$?"],
            limits,
        )
        assert result["returncode"] != 0 or "exitcode=0" not in result["stdout"], \
            "Network access succeeded despite unshare_net=True"

    @pytest.mark.skipif(not BWRAP_AVAILABLE, reason="bwrap required for live network test")
    def test_dns_lookup_blocked(self, runner, limits):
        """DNS resolution should fail inside network-isolated sandbox."""
        policy = BwrapPolicy(
            bind_ro=["/usr", "/lib", "/lib64", "/bin"],
            unshare_net=True,
        )
        result = runner.run(
            policy,
            ["bash", "-c", "getent hosts example.com 2>&1 || echo BLOCKED"],
            limits,
        )
        # Either non-zero return or "BLOCKED"
        assert result["returncode"] != 0 or "BLOCKED" in result["stdout"]

    def test_policy_net_unshared_by_default(self):
        """The default BwrapPolicy must have unshare_net=True."""
        policy = BwrapPolicy()
        assert policy.unshare_net is True, \
            "Default BwrapPolicy must isolate the network"

    def test_bwrap_args_contain_unshare_net(self, runner, default_policy):
        args = runner._build_bwrap_args(
            default_policy, ["echo"], "/tmp/work", "/usr/bin/bwrap"
        )
        assert "--unshare-net" in args


# ─── 2. Filesystem isolation ──────────────────────────────────────────────────

class TestFilesystemIsolation:
    @pytest.mark.skipif(not BWRAP_AVAILABLE, reason="bwrap required for live FS test")
    def test_host_home_not_visible(self, runner, limits):
        """The /home directory must not be accessible inside the sandbox."""
        policy = BwrapPolicy(
            bind_ro=["/usr", "/lib", "/lib64", "/bin"],
            unshare_net=True,
        )
        result = runner.run(
            policy,
            ["bash", "-c", "ls /home 2>&1 || echo NO_HOME"],
            limits,
        )
        # /home should not exist or be empty inside the sandbox
        assert "NO_HOME" in result["stdout"] or result["returncode"] != 0 or \
               result["stdout"].strip() == ""

    @pytest.mark.skipif(not BWRAP_AVAILABLE, reason="bwrap required for live FS test")
    def test_host_etc_shadow_not_readable(self, runner, limits):
        """The /etc/shadow file must not be readable inside the sandbox."""
        policy = BwrapPolicy(
            bind_ro=["/usr", "/lib", "/lib64", "/bin"],
            unshare_net=True,
        )
        result = runner.run(
            policy,
            ["bash", "-c", "cat /etc/shadow 2>&1 || echo BLOCKED"],
            limits,
        )
        assert result["returncode"] != 0 or "BLOCKED" in result["stdout"]

    def test_denied_path_raises_before_bwrap(self, runner):
        """PrivilegeEscalationAttempt must be raised before bwrap is called."""
        policy = BwrapPolicy(bind_ro=["/root"])
        with patch("subprocess.run") as mock_run:
            with pytest.raises(PrivilegeEscalationAttempt):
                runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")
            mock_run.assert_not_called()

    def test_symlink_escape_blocked_at_policy_level(self, runner, tmp_path):
        """A symlink in bind_ro pointing outside the allowlist is rejected."""
        symlink = tmp_path / "escape"
        symlink.symlink_to("/etc/ssh")
        policy = BwrapPolicy(bind_ro=[str(symlink)])
        with pytest.raises(PrivilegeEscalationAttempt):
            runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")

    def test_path_traversal_blocked_at_policy_level(self, runner):
        """Path like /tmp/../etc/shadow is resolved and blocked."""
        policy = BwrapPolicy(bind_ro=["/tmp/../etc/shadow"])
        with pytest.raises(PrivilegeEscalationAttempt):
            runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")

    @pytest.mark.skipif(not BWRAP_AVAILABLE, reason="bwrap required for live FS test")
    def test_workdir_writable_inside_sandbox(self, runner, limits):
        """The working directory must be writable inside the sandbox."""
        policy = BwrapPolicy(
            bind_ro=["/usr", "/lib", "/lib64", "/bin"],
            unshare_net=True,
        )
        result = runner.run(
            policy,
            ["bash", "-c", "echo 'test' > /tmp/out.txt && cat /tmp/out.txt"],
            limits,
        )
        assert result["returncode"] == 0 or "test" in result["stdout"]


# ─── 3. Process isolation ─────────────────────────────────────────────────────

class TestProcessIsolation:
    @pytest.mark.skipif(not BWRAP_AVAILABLE, reason="bwrap required for live PID test")
    def test_pid_namespace_active(self, runner, limits):
        """With unshare_pid=True, PID 1 inside the sandbox is not the host init."""
        # /proc must NOT be in bind_ro: binding the host /proc would override bwrap's
        # --proc /proc and leak the host PID namespace into the sandbox.
        # bwrap creates a fresh proc for the new PID namespace automatically.
        policy = BwrapPolicy(
            bind_ro=["/usr", "/lib", "/lib64", "/bin"],
            unshare_net=True,
            unshare_pid=True,
        )
        result = runner.run(
            policy,
            ["bash", "-c", "cat /proc/1/comm 2>/dev/null || echo ISOLATED"],
            limits,
        )
        # Inside the PID namespace, /proc/1/comm is NOT "systemd" or the host init
        comm = result["stdout"].strip()
        assert comm not in ("systemd", "init", "launchd"), \
            f"Host PID 1 visible inside sandbox: {comm!r}"

    def test_bwrap_args_contain_unshare_pid(self, runner):
        policy = BwrapPolicy(unshare_pid=True)
        args = runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")
        assert "--unshare-pid" in args

    def test_bwrap_args_contain_unshare_ipc(self, runner):
        policy = BwrapPolicy(unshare_ipc=True)
        args = runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")
        assert "--unshare-ipc" in args

    def test_die_with_parent_in_args(self, runner):
        policy = BwrapPolicy(die_with_parent=True)
        args = runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")
        assert "--die-with-parent" in args


# ─── 4. Resource limits ───────────────────────────────────────────────────────

class TestResourceLimits:
    @pytest.mark.skipif(not BWRAP_AVAILABLE, reason="bwrap required for live timeout test")
    def test_timeout_kills_long_running_process(self, runner):
        """A process that runs longer than timeout_seconds must be killed."""
        policy = BwrapPolicy(
            bind_ro=["/usr", "/lib", "/lib64", "/bin"],
            unshare_net=True,
        )
        limits = ResourceLimits(timeout_seconds=2)
        with pytest.raises(subprocess.TimeoutExpired):
            runner.run(policy, ["sleep", "30"], limits)

    def test_output_size_limit_enforced_mock(self, runner):
        """Output exceeding max_output_bytes raises ValueError even under mock."""
        import types
        policy = BwrapPolicy()
        limits = ResourceLimits(timeout_seconds=5, max_output_bytes=100)

        def huge_run(args, **kwargs):
            r = types.SimpleNamespace(
                stdout="x" * 200,
                stderr="",
                returncode=0,
            )
            return r

        with patch("shutil.which", return_value="/usr/bin/bwrap"):
            with patch("subprocess.run", side_effect=huge_run):
                with pytest.raises(ValueError, match="exceeds limit"):
                    runner.run(policy, ["echo"], limits)

    @pytest.mark.skipif(not BWRAP_AVAILABLE, reason="bwrap required for live memory test")
    def test_safe_command_completes_within_limits(self, runner):
        """echo in sandbox must complete quickly."""
        policy = BwrapPolicy(
            bind_ro=["/usr", "/lib", "/lib64", "/bin"],
            unshare_net=True,
        )
        limits = ResourceLimits(timeout_seconds=10)
        result = runner.run(policy, ["echo", "isolated"], limits)
        assert result["returncode"] == 0
        assert "isolated" in result["stdout"]


# ─── 5. Privilege escalation detection ───────────────────────────────────────

class TestPrivilegeEscalationDetection:
    @pytest.mark.parametrize("path,rw", [
        ("/root/.ssh/id_rsa", False),
        ("/home/user/", False),
        ("/etc/shadow", False),
        ("/etc/passwd", False),
        ("/etc/ssh/sshd_config", False),
        ("/var/run/docker.sock", True),
        ("/root", True),
    ])
    def test_sensitive_path_blocked(self, path, rw):
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path(path, rw=rw)

    @pytest.mark.parametrize("path,rw", [
        ("/usr/bin", False),
        ("/usr/lib", False),
        ("/lib", False),
        ("/tmp", True),
    ])
    def test_allowed_path_accepted(self, path, rw):
        # Just verify no exception — actual path may not exist on disk
        try:
            result = validate_bind_path(path, rw=rw)
            assert isinstance(result, str)
        except PrivilegeEscalationAttempt:
            pytest.fail(f"Allowlisted path {path!r} (rw={rw}) was incorrectly blocked")

    def test_privilege_escalation_raised_in_bwrap_run(self, runner):
        """PrivilegeEscalationAttempt propagates out of run() before subprocess.run."""
        policy = BwrapPolicy(bind_ro=["/root"])
        with patch("shutil.which", return_value="/usr/bin/bwrap"):
            with patch("subprocess.run") as mock_run:
                with pytest.raises(PrivilegeEscalationAttempt):
                    runner.run(policy, ["echo"], ResourceLimits())
                mock_run.assert_not_called()

    def test_no_bwrap_fallback_ever(self, runner):
        """With bwrap absent, run() raises SandboxRequired, NOT subprocess with the raw cmd."""
        with patch("shutil.which", return_value=None):
            with patch("subprocess.run") as mock_run:
                with pytest.raises(SandboxRequired):
                    runner.run(BwrapPolicy(), ["id"], ResourceLimits())
                mock_run.assert_not_called()

    def test_workdir_outside_tmp_blocked(self, runner):
        """workdir outside /tmp is a privilege escalation."""
        with patch("shutil.which", return_value="/usr/bin/bwrap"):
            with pytest.raises(PrivilegeEscalationAttempt):
                runner.run(
                    BwrapPolicy(),
                    ["echo"],
                    ResourceLimits(),
                    workdir="/home/user/workdir",
                )
