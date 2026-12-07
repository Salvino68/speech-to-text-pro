"""
Tests for audio.speech_probe capability — full autonomous lifecycle.

Layers:
  1. Unit tests (mocked ffprobe) — fast, no external deps
  2. Integration tests (real ffprobe, synthetic WAV) — require ffmpeg
  3. Full HERMES lifecycle tests — registry + approval gate + audit log
  4. Security tests — injection, path traversal, output limits
"""
import json
import struct
import subprocess
import wave
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cap.approval.gate import ApprovalGate
from hermes_cap.audit.log import AuditLog
from hermes_cap.capabilities.audio_speech_probe import (
    AudioProbeError,
    AudioProbeResult,
    FileNotFoundError,
    ProbeTimeoutError,
    UnsupportedFormatError,
    probe_audio,
    result_to_hermes_response,
)
from hermes_cap.capabilities.audio_speech_probe_definition import (
    CAPABILITY_ID,
    CAPABILITY_VERSION,
    get_capability_definition,
)
from hermes_cap.registry.schema import CapabilityStatus
from hermes_cap.registry.store import CapabilityStore


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_wav(path: Path, duration_sec: float = 1.0, sample_rate: int = 16000) -> Path:
    """Write a minimal valid WAV file with a square wave."""
    n_samples = int(sample_rate * duration_sec)
    with wave.open(str(path), "w") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frame = b"".join(
            struct.pack("<h", 16000 if i % 100 < 50 else -16000)
            for i in range(n_samples)
        )
        wf.writeframes(frame)
    return path


FFPROBE_AVAILABLE = (
    subprocess.run(["which", "ffprobe"], capture_output=True).returncode == 0
)


MOCK_FFPROBE_JSON = json.dumps({
    "streams": [
        {
            "codec_type": "audio",
            "codec_name": "pcm_s16le",
            "sample_rate": "16000",
            "channels": 1,
            "channel_layout": "mono",
            "duration": "2.0",
            "bit_rate": "256000",
        }
    ],
    "format": {
        "filename": "/tmp/test.wav",
        "format_name": "wav",
        "duration": "2.0",
        "size": "64044",
        "bit_rate": "256032",
    },
})


def _mock_run(json_output=MOCK_FFPROBE_JSON, returncode=0, stderr=b""):
    mock_result = MagicMock()
    mock_result.returncode = returncode
    mock_result.stdout = json_output.encode() if isinstance(json_output, str) else json_output
    mock_result.stderr = stderr
    return mock_result


# ---------------------------------------------------------------------------
# 1. Unit tests (mocked subprocess)
# ---------------------------------------------------------------------------

class TestUnitProbeAudio:
    @patch("hermes_cap.capabilities.audio_speech_probe.subprocess.run")
    def test_basic_parse(self, mock_run, tmp_path):
        wav = _make_wav(tmp_path / "test.wav")
        mock_run.return_value = _mock_run()
        result = probe_audio(str(wav))
        assert isinstance(result, AudioProbeResult)
        assert result.format_name == "wav"
        assert abs(result.duration_seconds - 2.0) < 0.001

    @patch("hermes_cap.capabilities.audio_speech_probe.subprocess.run")
    def test_stream_details(self, mock_run, tmp_path):
        wav = _make_wav(tmp_path / "test.wav")
        mock_run.return_value = _mock_run()
        result = probe_audio(str(wav), include_streams=True)
        assert len(result.streams) == 1
        s = result.streams[0]
        assert s.codec_name == "pcm_s16le"
        assert s.sample_rate == 16000
        assert s.channels == 1

    @patch("hermes_cap.capabilities.audio_speech_probe.subprocess.run")
    def test_no_streams_flag(self, mock_run, tmp_path):
        wav = _make_wav(tmp_path / "test.wav")
        json_no_streams = json.dumps({
            "format": {"format_name": "wav", "duration": "1.0", "size": "32044", "bit_rate": "256000"}
        })
        mock_run.return_value = _mock_run(json_no_streams)
        result = probe_audio(str(wav), include_streams=False)
        assert result.streams == []

    def test_file_not_found_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            probe_audio(str(tmp_path / "nonexistent.wav"))

    @patch("hermes_cap.capabilities.audio_speech_probe.subprocess.run")
    def test_timeout_raises(self, mock_run, tmp_path):
        import subprocess as sp
        wav = _make_wav(tmp_path / "test.wav")
        mock_run.side_effect = sp.TimeoutExpired(cmd=["ffprobe"], timeout=10)
        with pytest.raises(ProbeTimeoutError):
            probe_audio(str(wav), timeout_seconds=10)

    @patch("hermes_cap.capabilities.audio_speech_probe.subprocess.run")
    def test_unsupported_format_raises(self, mock_run, tmp_path):
        p = tmp_path / "bad.xyz"
        p.write_bytes(b"not audio")
        mock_run.return_value = _mock_run(
            json_output=b"", returncode=1,
            stderr=b"Invalid data found when processing input",
        )
        with pytest.raises(UnsupportedFormatError):
            probe_audio(str(p))

    @patch("hermes_cap.capabilities.audio_speech_probe.subprocess.run")
    def test_broken_json_raises(self, mock_run, tmp_path):
        wav = _make_wav(tmp_path / "test.wav")
        mock_run.return_value = _mock_run(json_output="{not valid json")
        with pytest.raises(AudioProbeError):
            probe_audio(str(wav))

    @patch("hermes_cap.capabilities.audio_speech_probe.subprocess.run")
    def test_output_size_limit(self, mock_run, tmp_path):
        wav = _make_wav(tmp_path / "test.wav")
        huge = b"x" * (65 * 1024 + 1)
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = huge
        mock_result.stderr = b""
        mock_run.return_value = mock_result
        with pytest.raises(AudioProbeError, match="safety limit"):
            probe_audio(str(wav))

    @patch("hermes_cap.capabilities.audio_speech_probe.subprocess.run")
    def test_subprocess_called_as_list_no_shell(self, mock_run, tmp_path):
        """Verify subprocess.run is called with a list arg (no shell=True)."""
        wav = _make_wav(tmp_path / "test.wav")
        mock_run.return_value = _mock_run()
        probe_audio(str(wav))
        args, kwargs = mock_run.call_args
        cmd = args[0]
        assert isinstance(cmd, list), "subprocess must be called with a list, not a string"
        assert kwargs.get("shell", False) is False


class TestUnitHermesResponse:
    @patch("hermes_cap.capabilities.audio_speech_probe.subprocess.run")
    def test_response_shape(self, mock_run, tmp_path):
        wav = _make_wav(tmp_path / "test.wav")
        mock_run.return_value = _mock_run()
        result = probe_audio(str(wav))
        resp = result_to_hermes_response(result)
        assert "format" in resp
        assert "duration_seconds" in resp
        assert "audio_streams" in resp
        assert isinstance(resp["stream_count"], int)

    @patch("hermes_cap.capabilities.audio_speech_probe.subprocess.run")
    def test_duration_rounded(self, mock_run, tmp_path):
        wav = _make_wav(tmp_path / "test.wav")
        mock_run.return_value = _mock_run()
        result = probe_audio(str(wav))
        resp = result_to_hermes_response(result)
        assert isinstance(resp["duration_seconds"], float)
        decimal_part = str(resp["duration_seconds"]).split(".")[-1]
        assert len(decimal_part) <= 3


# ---------------------------------------------------------------------------
# 2. Integration tests (real ffprobe, synthetic WAV)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not FFPROBE_AVAILABLE, reason="ffprobe not installed")
class TestIntegrationRealFfprobe:
    def test_wav_duration(self, tmp_path):
        wav = _make_wav(tmp_path / "speech.wav", duration_sec=2.0, sample_rate=16000)
        result = probe_audio(str(wav))
        assert abs(result.duration_seconds - 2.0) < 0.1

    def test_wav_format_name(self, tmp_path):
        wav = _make_wav(tmp_path / "speech.wav")
        result = probe_audio(str(wav))
        assert "wav" in result.format_name.lower()

    def test_wav_stream_codec(self, tmp_path):
        wav = _make_wav(tmp_path / "speech.wav", sample_rate=16000)
        result = probe_audio(str(wav), include_streams=True)
        assert len(result.streams) >= 1
        s = result.streams[0]
        assert "pcm" in s.codec_name.lower()
        assert s.sample_rate == 16000
        assert s.channels == 1

    def test_wav_size_bytes(self, tmp_path):
        wav = _make_wav(tmp_path / "speech.wav", duration_sec=1.0, sample_rate=16000)
        result = probe_audio(str(wav))
        actual_size = wav.stat().st_size
        assert abs(result.size_bytes - actual_size) < 100

    def test_timeout_respected(self, tmp_path):
        wav = _make_wav(tmp_path / "speech.wav")
        result = probe_audio(str(wav), timeout_seconds=30)
        assert result.duration_seconds > 0

    def test_hermes_response_integration(self, tmp_path):
        wav = _make_wav(tmp_path / "speech.wav", duration_sec=0.5)
        result = probe_audio(str(wav))
        resp = result_to_hermes_response(result)
        assert resp["stream_count"] >= 1
        assert resp["duration_seconds"] > 0.0
        assert resp["size_bytes"] > 0


# ---------------------------------------------------------------------------
# 3. Full HERMES Lifecycle tests
# ---------------------------------------------------------------------------

class TestFullLifecycle:
    """
    Demonstrates the complete autonomous capability lifecycle:
      DRAFT → PENDING_REVIEW → (MC token) → APPROVED → ACTIVE → DEACTIVATED
    """

    def test_capability_definition_valid(self):
        cap = get_capability_definition()
        assert cap.id == CAPABILITY_ID
        assert cap.version == CAPABILITY_VERSION
        assert cap.status == CapabilityStatus.DRAFT
        assert cap.permissions.network is False

    def test_draft_registered_in_store(self, tmp_path):
        store = CapabilityStore(str(tmp_path / "registry.json"))
        cap = get_capability_definition()
        store.add(cap)
        fetched = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        assert fetched.status == CapabilityStatus.DRAFT

    def test_draft_to_pending_review(self, tmp_path):
        store = CapabilityStore(str(tmp_path / "registry.json"))
        cap = get_capability_definition()
        store.add(cap)
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.PENDING_REVIEW)
        fetched = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        assert fetched.status == CapabilityStatus.PENDING_REVIEW

    def test_pending_to_approved_requires_mc_token(self, tmp_path):
        store = CapabilityStore(str(tmp_path / "registry.json"))
        cap = get_capability_definition()
        store.add(cap)
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.PENDING_REVIEW)

        mc_key = ApprovalGate.generate_mc_key()
        gate = ApprovalGate()
        pending_cap = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        approval = gate.create_approval_record(pending_cap, mc_key)
        store.update_status(
            CAPABILITY_ID, CAPABILITY_VERSION,
            CapabilityStatus.APPROVED,
            approval=approval,
            actor="mission_control",
        )
        fetched = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        assert fetched.status == CapabilityStatus.APPROVED

    def test_approved_to_active(self, tmp_path):
        store = CapabilityStore(str(tmp_path / "registry.json"))
        cap = get_capability_definition()
        store.add(cap)
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.PENDING_REVIEW)
        mc_key = ApprovalGate.generate_mc_key()
        gate = ApprovalGate()
        pending_cap = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        approval = gate.create_approval_record(pending_cap, mc_key)
        store.update_status(
            CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.APPROVED,
            approval=approval, actor="mission_control",
        )
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.ACTIVE)
        fetched = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        assert fetched.status == CapabilityStatus.ACTIVE

    def test_active_can_execute_check(self, tmp_path):
        store = CapabilityStore(str(tmp_path / "registry.json"))
        cap = get_capability_definition()
        store.add(cap)
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.PENDING_REVIEW)
        mc_key = ApprovalGate.generate_mc_key()
        gate = ApprovalGate()
        pending_cap = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        approval = gate.create_approval_record(pending_cap, mc_key)
        store.update_status(
            CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.APPROVED,
            approval=approval, actor="mission_control",
        )
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.ACTIVE)
        active_cap = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        mc_pub_key = ApprovalGate.get_public_key_bytes(mc_key)
        ok, reason = gate.can_execute(active_cap, mc_pub_key)
        assert ok is True, f"can_execute should return True but got: {reason}"

    def test_active_to_deactivated(self, tmp_path):
        store = CapabilityStore(str(tmp_path / "registry.json"))
        cap = get_capability_definition()
        store.add(cap)
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.PENDING_REVIEW)
        mc_key = ApprovalGate.generate_mc_key()
        gate = ApprovalGate()
        pending_cap = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        approval = gate.create_approval_record(pending_cap, mc_key)
        store.update_status(
            CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.APPROVED,
            approval=approval, actor="mission_control",
        )
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.ACTIVE)
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.DEACTIVATED)
        fetched = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        assert fetched.status == CapabilityStatus.DEACTIVATED

    def test_audit_log_records_lifecycle(self, tmp_path):
        log = AuditLog(str(tmp_path / "audit.jsonl"))
        log.initialize()
        store = CapabilityStore(str(tmp_path / "registry.json"))
        cap = get_capability_definition()
        store.add(cap)

        log.append("capability_registered", CAPABILITY_ID, CAPABILITY_VERSION, "hermes", "success")
        log.append("status_transition", CAPABILITY_ID, CAPABILITY_VERSION, "hermes", "success",
                   details={"from": "draft", "to": "pending_review"})
        log.append("mc_approval_granted", CAPABILITY_ID, CAPABILITY_VERSION, "mission_control", "success")
        log.append("capability_activated", CAPABILITY_ID, CAPABILITY_VERSION, "hermes", "success")

        entries = log.read_all()
        events = [e["event"] for e in entries]
        assert "capability_registered" in events
        assert "mc_approval_granted" in events
        ok, _ = log.verify_chain()
        assert ok, "Audit log chain must be valid after lifecycle"

    def test_hermes_tool_schema_generated(self):
        cap = get_capability_definition()
        schema = cap.to_hermes_tool()
        assert "name" in schema
        assert "parameters" in schema
        props = schema["parameters"]["properties"]
        assert "input_path" in props
        required = schema["parameters"]["required"]
        assert "input_path" in required

    def test_draft_cannot_execute(self, tmp_path):
        store = CapabilityStore(str(tmp_path / "registry.json"))
        cap = get_capability_definition()
        store.add(cap)
        draft_cap = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        mc_key = ApprovalGate.generate_mc_key()
        mc_pub_key = ApprovalGate.get_public_key_bytes(mc_key)
        gate = ApprovalGate()
        ok, _ = gate.can_execute(draft_cap, mc_pub_key)
        assert ok is False


# ---------------------------------------------------------------------------
# 4. Security tests
# ---------------------------------------------------------------------------

class TestSecurity:
    def test_no_shell_injection_in_path(self, tmp_path):
        """Subprocess list args prevent shell metacharacter expansion."""
        malicious = str(tmp_path / "file; rm -rf /tmp/pwned.wav")
        with pytest.raises((FileNotFoundError, AudioProbeError)):
            probe_audio(malicious)
        assert not Path("/tmp/pwned").exists()

    def test_path_must_be_existing_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            probe_audio(str(tmp_path / "not_there.wav"))

    def test_directory_path_raises(self, tmp_path):
        with pytest.raises(AudioProbeError):
            probe_audio(str(tmp_path))

    def test_capability_network_access_is_false(self):
        cap = get_capability_definition()
        assert cap.permissions.network is False

    def test_capability_write_paths_empty(self):
        cap = get_capability_definition()
        assert cap.permissions.file_write == []

    def test_bwrap_policy_unshares_net(self):
        cap = get_capability_definition()
        assert cap.bwrap_policy.unshare_net is True

    @patch("hermes_cap.capabilities.audio_speech_probe.subprocess.run")
    def test_max_output_bytes_enforced(self, mock_run, tmp_path):
        wav = _make_wav(tmp_path / "test.wav")
        huge = b"A" * (65 * 1024 + 1)
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = huge
        mock_result.stderr = b""
        mock_run.return_value = mock_result
        with pytest.raises(AudioProbeError, match="safety limit"):
            probe_audio(str(wav))

    def test_hermes_tool_name_safe_chars(self):
        """Tool name in HERMES schema must not enable injection — dots are acceptable."""
        cap = get_capability_definition()
        schema = cap.to_hermes_tool()
        name = schema["name"]
        # name uses dot notation (audio.speech_probe); verify no shell-unsafe chars
        unsafe = set(name) - set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
        assert not unsafe, f"Unsafe chars in tool name: {unsafe}"

    def test_no_self_approval_without_mc_key(self, tmp_path):
        """HERMES cannot approve its own capability without the MC key."""
        store = CapabilityStore(str(tmp_path / "registry.json"))
        cap = get_capability_definition()
        store.add(cap)
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.PENDING_REVIEW)
        # Attempt approval with wrong key
        wrong_key = ApprovalGate.generate_mc_key()
        real_key = ApprovalGate.generate_mc_key()
        gate = ApprovalGate()
        pending_cap = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        # Create approval with wrong key, then verify with real key
        approval = gate.create_approval_record(pending_cap, wrong_key)
        store.update_status(
            CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.APPROVED,
            approval=approval, actor="mission_control",
        )
        store.update_status(CAPABILITY_ID, CAPABILITY_VERSION, CapabilityStatus.ACTIVE)
        active_cap = store.get(CAPABILITY_ID, CAPABILITY_VERSION)
        real_pub_key = ApprovalGate.get_public_key_bytes(real_key)
        ok, reason = gate.can_execute(active_cap, real_pub_key)
        assert ok is False, "Token from wrong key must not verify with real key"
