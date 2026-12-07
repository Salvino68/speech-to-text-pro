"""Tests for BwrapRunner — primarily the hard SandboxRequired failure path."""

import pytest
from unittest.mock import patch

from hermes_cap.sandbox.bwrap_runner import BwrapRunner
from hermes_cap.registry.schema import BwrapPolicy, ResourceLimits, SandboxRequired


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
