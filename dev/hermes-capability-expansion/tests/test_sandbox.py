"""Tests for BwrapRunner — SandboxRequired, bind-mount allowlist, and live execution."""

import os
import pytest
from pathlib import Path
from unittest.mock import patch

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


@pytest.fixture
def runner():
    return BwrapRunner()


@pytest.fixture
def policy():
    return BwrapPolicy(unshare_net=True, unshare_pid=True)


@pytest.fixture
def limits():
    return ResourceLimits(timeout_seconds=5)


class TestIsAvailable:
    def test_returns_bool(self):
        result = BwrapRunner.is_available()
        assert isinstance(result, bool)


class TestSandboxRequired:
    def test_raises_when_bwrap_absent(self, runner, policy, limits):
        """When bwrap is not installed, run() must raise SandboxRequired — no fallback."""
        with patch("shutil.which", return_value=None):
            with pytest.raises(SandboxRequired) as exc_info:
                runner.run(policy, ["echo", "hello"], limits)
        msg = str(exc_info.value)
        assert "bwrap" in msg.lower()
        assert "BLOCKED" in msg

    def test_no_subprocess_run_called_when_bwrap_absent(self, runner, policy, limits):
        """subprocess.run must NEVER be called if bwrap is absent."""
        with patch("shutil.which", return_value=None):
            with patch("subprocess.run") as mock_run:
                with pytest.raises(SandboxRequired):
                    runner.run(policy, ["echo", "hello"], limits)
                mock_run.assert_not_called()

    def test_error_message_contains_install_hint(self, runner, policy, limits):
        with patch("shutil.which", return_value=None):
            with pytest.raises(SandboxRequired) as exc_info:
                runner.run(policy, ["echo", "hello"], limits)
        assert "bubblewrap" in str(exc_info.value)


class TestBwrapArgs:
    """Test _build_bwrap_args without actually running bwrap."""

    def test_unshare_net_included_by_default(self, runner, policy):
        args = runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")
        assert "--unshare-net" in args

    def test_unshare_pid_included(self, runner, policy):
        args = runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")
        assert "--unshare-pid" in args

    def test_cmd_args_after_double_dash(self, runner, policy):
        args = runner._build_bwrap_args(policy, ["echo", "hello"], "/tmp/work", "/usr/bin/bwrap")
        double_dash_idx = args.index("--")
        cmd_part = args[double_dash_idx + 1:]
        assert cmd_part == ["echo", "hello"]

    def test_no_shell_true(self, runner, policy, limits):
        """Verify that subprocess.run is called with a list, not a string (no shell injection)."""
        called_args = {}
        def capture_run(args, **kwargs):
            called_args["args"] = args
            called_args["shell"] = kwargs.get("shell", False)
            # Return a mock result
            import types
            r = types.SimpleNamespace(stdout="", stderr="", returncode=0)
            return r

        with patch("shutil.which", return_value="/usr/bin/bwrap"):
            with patch("subprocess.run", side_effect=capture_run):
                runner.run(policy, ["echo", "test"], limits)

        assert isinstance(called_args.get("args"), list)
        assert called_args.get("shell") is False


# ─── F-04: Bind-mount allowlist ───────────────────────────────────────────────

class TestValidateBindPath:
    def test_allowed_ro_prefix_accepted(self, tmp_path):
        """Paths under allowed RO prefixes must pass validation."""
        # /usr is always in the allowlist; we test with a canonical path
        result = validate_bind_path("/usr/bin/python3", rw=False)
        assert result.startswith("/")

    def test_allowed_rw_prefix_accepted(self, tmp_path):
        result = validate_bind_path("/tmp", rw=True)
        assert result == "/tmp"

    def test_path_outside_allowlist_raises(self):
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path("/opt/someapp", rw=False)

    def test_home_directory_denied(self):
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path("/home/user", rw=False)

    def test_root_home_denied(self):
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path("/root", rw=False)

    def test_etc_shadow_denied(self):
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path("/etc/shadow", rw=False)

    def test_etc_shadow_subdirectory_denied(self):
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path("/etc/shadow/fakesub", rw=False)

    def test_docker_socket_denied(self):
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path("/var/run/docker.sock", rw=False)

    def test_etc_ssh_denied(self):
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path("/etc/ssh", rw=False)

    def test_rw_path_in_ro_allowlist_only_rejected(self):
        """A RO-only path like /usr must not be mountable as rw."""
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path("/usr", rw=True)

    def test_path_traversal_attack_blocked(self, tmp_path):
        """Path like /tmp/../etc/shadow must resolve to /etc/shadow and be blocked."""
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path("/tmp/../etc/shadow", rw=False)

    def test_symlink_escape_blocked(self, tmp_path):
        """A symlink inside /tmp pointing to /etc/shadow must be blocked after realpath."""
        symlink = tmp_path / "escape_link"
        symlink.symlink_to("/etc/shadow")
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path(str(symlink), rw=False)

    def test_symlink_into_home_blocked(self, tmp_path):
        """A symlink into /home is blocked even if the symlink lives under /tmp."""
        symlink = tmp_path / "home_link"
        symlink.symlink_to("/home")
        with pytest.raises(PrivilegeEscalationAttempt):
            validate_bind_path(str(symlink), rw=False)

    def test_returned_path_is_canonical(self, tmp_path):
        """validate_bind_path returns the realpath, not the original."""
        # /tmp is canonical; a path with trailing slash or double slash normalizes
        result = validate_bind_path("/tmp/", rw=True)
        assert not result.endswith("/") or result == "/"


class TestAllowlistPolicy:
    """Validate that BwrapRunner respects allowlist in _build_bwrap_args."""

    def test_valid_ro_path_in_policy_accepted(self, runner):
        """Policy with an allowed RO path must build args without raising."""
        policy = BwrapPolicy(bind_ro=["/usr/bin"], unshare_net=True)
        args = runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")
        assert "--ro-bind" in args

    def test_invalid_ro_path_in_policy_raises(self, runner):
        """Policy with a denied path must raise PrivilegeEscalationAttempt."""
        policy = BwrapPolicy(bind_ro=["/home/user/secrets"], unshare_net=True)
        with pytest.raises(PrivilegeEscalationAttempt):
            runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")

    def test_symlink_in_policy_raises(self, runner, tmp_path):
        symlink = tmp_path / "escape"
        symlink.symlink_to("/etc/ssh")
        policy = BwrapPolicy(bind_ro=[str(symlink)], unshare_net=True)
        with pytest.raises(PrivilegeEscalationAttempt):
            runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")

    def test_docker_socket_in_policy_raises(self, runner):
        policy = BwrapPolicy(bind_rw=["/var/run/docker.sock"])
        with pytest.raises(PrivilegeEscalationAttempt):
            runner._build_bwrap_args(policy, ["echo"], "/tmp/work", "/usr/bin/bwrap")


@pytest.mark.skipif(
    not BwrapRunner.is_available(),
    reason="bwrap not installed in this environment"
)
class TestLiveExecution:
    def test_echo_in_sandbox(self, runner):
        result = runner.run(
            BwrapPolicy(unshare_net=True),
            ["echo", "hello from sandbox"],
            ResourceLimits(timeout_seconds=5),
        )
        assert result["returncode"] == 0
        assert "hello from sandbox" in result["stdout"]

    def test_no_network_access(self, runner):
        """With unshare_net=True, curl/wget should fail."""
        result = runner.run(
            BwrapPolicy(unshare_net=True),
            ["curl", "--max-time", "2", "http://example.com"],
            ResourceLimits(timeout_seconds=5),
        )
        assert result["returncode"] != 0
