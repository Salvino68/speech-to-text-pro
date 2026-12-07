"""
CapabilityDefinition for audio.speech_probe.

This module provides the canonical definition used by the HERMES registry.
To register, call get_capability_definition() and pass to CapabilityStore.add().
"""
from hermes_cap.registry.schema import (
    BwrapPolicy,
    CapabilityDefinition,
    CapabilityStatus,
    ImplementationRef,
    ParameterDef,
    PermissionSet,
    ResourceLimits,
)


CAPABILITY_ID = "audio.speech_probe"
CAPABILITY_VERSION = "0.1.0"


def get_capability_definition() -> CapabilityDefinition:
    return CapabilityDefinition(
        id=CAPABILITY_ID,
        version=CAPABILITY_VERSION,
        name="Audio Speech Probe",
        description=(
            "Extract metadata from a local audio file using ffprobe (ffmpeg). "
            "Returns duration, format, codec, sample rate, channels, and bitrate. "
            "Runs offline — no network access. "
            "Intended as a pre-flight check before speech-to-text transcription."
        ),
        status=CapabilityStatus.DRAFT,
        parameters=[
            ParameterDef(
                name="input_path",
                type="path",
                description=(
                    "Absolute path to the local audio file to probe. "
                    "Supported formats: mp3, wav, ogg, flac, m4a, aac, opus, webm, mp4."
                ),
                required=True,
            ),
            ParameterDef(
                name="timeout_seconds",
                type="integer",
                description="Hard timeout for the ffprobe subprocess in seconds.",
                required=False,
                default=10,
                min_value=1,
                max_value=60,
            ),
            ParameterDef(
                name="include_streams",
                type="boolean",
                description="Whether to include per-stream codec details in the response.",
                required=False,
                default=True,
            ),
        ],
        side_effects=[],
        permissions=PermissionSet(
            file_read=["/"],
            file_write=[],
            network=False,
            subprocess=True,
        ),
        resource_limits=ResourceLimits(
            max_cpu_seconds=15,
            max_memory_mb=64,
            max_output_bytes=65536,
        ),
        bwrap_policy=BwrapPolicy(
            bind_ro=["/usr", "/lib", "/lib64", "/proc", "/dev"],
            bind_rw=[],
            unshare_net=True,
            unshare_pid=True,
            unshare_ipc=True,
        ),
        implementation=ImplementationRef(
            kind="python_function",
            module_or_command="hermes_cap.capabilities.audio_speech_probe",
            entrypoint="probe_audio",
        ),
    )
