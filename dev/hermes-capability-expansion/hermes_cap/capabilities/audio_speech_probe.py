"""
audio.speech_probe — ffprobe-based local audio metadata extraction.

Wraps ffprobe (part of ffmpeg) to extract duration, codec, sample rate,
channels, and bitrate from a local audio file without network access.
Directly relevant to speech-to-text-pro: pre-flight checks before STT.
"""
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


FFPROBE_BIN = "ffprobe"
MAX_OUTPUT_BYTES = 64 * 1024
DEFAULT_TIMEOUT_SECONDS = 10


class AudioProbeError(Exception):
    pass


class FileNotFoundError(AudioProbeError):
    pass


class UnsupportedFormatError(AudioProbeError):
    pass


class ProbeTimeoutError(AudioProbeError):
    pass


@dataclass
class AudioStreamInfo:
    codec_name: str
    sample_rate: int
    channels: int
    channel_layout: Optional[str]
    duration_seconds: Optional[float]
    bit_rate_kbps: Optional[float]


@dataclass
class AudioProbeResult:
    file_path: str
    format_name: str
    duration_seconds: float
    bit_rate_kbps: Optional[float]
    size_bytes: int
    streams: list[AudioStreamInfo]


def _resolve_and_validate_path(input_path: str) -> Path:
    """Resolve path and enforce it is an existing regular file."""
    p = Path(input_path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"Audio file not found: {input_path!r}")
    if not p.is_file():
        raise AudioProbeError(f"Path is not a regular file: {input_path!r}")
    return p


def probe_audio(
    input_path: str,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    include_streams: bool = True,
) -> AudioProbeResult:
    """
    Extract audio metadata from a local file using ffprobe.

    Args:
        input_path: Absolute or relative path to audio file.
        timeout_seconds: Hard limit for the ffprobe subprocess.
        include_streams: Whether to include per-stream details.

    Returns:
        AudioProbeResult with format and stream information.

    Raises:
        FileNotFoundError: Input file does not exist.
        UnsupportedFormatError: ffprobe cannot parse the file.
        ProbeTimeoutError: ffprobe exceeded timeout.
        AudioProbeError: Any other ffprobe error.
    """
    resolved = _resolve_and_validate_path(input_path)

    cmd = [
        FFPROBE_BIN,
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
    ]
    if include_streams:
        cmd.append("-show_streams")
    cmd.append(str(resolved))

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ProbeTimeoutError(
            f"ffprobe timed out after {timeout_seconds}s for {input_path!r}"
        )
    except FileNotFoundError:
        raise AudioProbeError(
            "ffprobe not found. Install ffmpeg to use audio.speech_probe."
        )

    if len(result.stdout) + len(result.stderr) > MAX_OUTPUT_BYTES:
        raise AudioProbeError("ffprobe output exceeded safety limit")

    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        if "Invalid data found" in stderr or "moov atom not found" in stderr:
            raise UnsupportedFormatError(
                f"Cannot parse audio file {input_path!r}: {stderr[:200]}"
            )
        raise AudioProbeError(
            f"ffprobe exited {result.returncode}: {stderr[:200]}"
        )

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AudioProbeError(f"Could not parse ffprobe JSON: {exc}") from exc

    fmt = data.get("format", {})
    duration_str = fmt.get("duration")
    duration = float(duration_str) if duration_str else 0.0
    br_str = fmt.get("bit_rate")
    br_kbps = float(br_str) / 1000.0 if br_str else None
    size_bytes = int(fmt.get("size", 0))
    format_name = fmt.get("format_name", "unknown")

    streams: list[AudioStreamInfo] = []
    if include_streams:
        for s in data.get("streams", []):
            if s.get("codec_type") != "audio":
                continue
            sr = int(s.get("sample_rate", 0))
            ch = int(s.get("channels", 0))
            ch_layout = s.get("channel_layout")
            s_dur_str = s.get("duration")
            s_dur = float(s_dur_str) if s_dur_str else None
            s_br_str = s.get("bit_rate")
            s_br = float(s_br_str) / 1000.0 if s_br_str else None
            streams.append(
                AudioStreamInfo(
                    codec_name=s.get("codec_name", "unknown"),
                    sample_rate=sr,
                    channels=ch,
                    channel_layout=ch_layout,
                    duration_seconds=s_dur,
                    bit_rate_kbps=s_br,
                )
            )

    return AudioProbeResult(
        file_path=str(resolved),
        format_name=format_name,
        duration_seconds=duration,
        bit_rate_kbps=br_kbps,
        size_bytes=size_bytes,
        streams=streams,
    )


def result_to_hermes_response(result: AudioProbeResult) -> dict:
    """Convert AudioProbeResult to HERMES tool response dict."""
    streams_out = []
    for s in result.streams:
        streams_out.append({
            "codec": s.codec_name,
            "sample_rate_hz": s.sample_rate,
            "channels": s.channels,
            "channel_layout": s.channel_layout,
            "duration_seconds": s.duration_seconds,
            "bit_rate_kbps": round(s.bit_rate_kbps, 1) if s.bit_rate_kbps else None,
        })
    return {
        "file_path": result.file_path,
        "format": result.format_name,
        "duration_seconds": round(result.duration_seconds, 3),
        "bit_rate_kbps": round(result.bit_rate_kbps, 1) if result.bit_rate_kbps else None,
        "size_bytes": result.size_bytes,
        "audio_streams": streams_out,
        "stream_count": len(streams_out),
    }
