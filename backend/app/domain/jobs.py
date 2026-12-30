from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.domain.audio import SPEED_DEFAULT
from app.domain.errors import ErrorType
from app.domain.subtitles import DocumentFormat


class JobStatus(StrEnum):
    QUEUED = "queued"
    PARSING = "parsing"
    TRANSLATING = "translating"
    PREPARING_TTS = "preparing_tts"
    GENERATING_AUDIO = "generating_audio"
    MERGING = "merging"
    COMPLETED = "completed"
    FAILED = "failed"


class JobMode(StrEnum):
    TRANSLATE = "translate"
    NARRATE = "narrate"
    SUBTITLE = "subtitle"
    UNKNOWN = "unknown"


class QueueTask(StrEnum):
    """What a queue entry of a job does."""

    PROCESS = "process"
    CHAPTERS = "chapters"
    M4B = "m4b"


@dataclass(frozen=True)
class QueueStats:
    workers: int
    waiting: int


class SrtTiming(StrEnum):
    """How narrate mode voices subtitles: one continuous read, or on the cue timeline."""

    CONTINUOUS = "continuous"
    ALIGNED = "aligned"


class IllegalJobTransition(Exception):
    def __init__(self, current: JobStatus, target: JobStatus) -> None:
        self.current = current
        self.target = target
        super().__init__(f"illegal job transition: {current.value} -> {target.value}")


_FORWARD: dict[JobStatus, JobStatus] = {
    JobStatus.QUEUED: JobStatus.PARSING,
    JobStatus.PARSING: JobStatus.TRANSLATING,
    JobStatus.TRANSLATING: JobStatus.PREPARING_TTS,
    JobStatus.PREPARING_TTS: JobStatus.GENERATING_AUDIO,
    JobStatus.GENERATING_AUDIO: JobStatus.MERGING,
    JobStatus.MERGING: JobStatus.COMPLETED,
}

_PIPELINE: tuple[JobStatus, ...] = (
    JobStatus.QUEUED,
    JobStatus.PARSING,
    JobStatus.TRANSLATING,
    JobStatus.PREPARING_TTS,
    JobStatus.GENERATING_AUDIO,
    JobStatus.MERGING,
    JobStatus.COMPLETED,
)
_PIPELINE_INDEX = {status: index for index, status in enumerate(_PIPELINE)}
_TERMINAL = frozenset({JobStatus.COMPLETED, JobStatus.FAILED})


def is_terminal(status: JobStatus) -> bool:
    return status in _TERMINAL


def is_at_or_past(current: JobStatus, target: JobStatus) -> bool:
    if current is JobStatus.FAILED or target is JobStatus.FAILED:
        return False
    current_index = _PIPELINE_INDEX.get(current)
    target_index = _PIPELINE_INDEX.get(target)
    if current_index is None or target_index is None:
        return False
    return current_index >= target_index


def can_transition(current: JobStatus, target: JobStatus, *, mode: JobMode | None = None) -> bool:
    if current is JobStatus.COMPLETED:
        return False
    if current is JobStatus.FAILED:
        return target is JobStatus.QUEUED
    if target is JobStatus.FAILED:
        return True
    # Translate-only jobs write the file after translation and never enter TTS.
    if (
        mode is JobMode.SUBTITLE
        and current is JobStatus.TRANSLATING
        and target is JobStatus.MERGING
    ):
        return True
    return _FORWARD.get(current) is target


def assert_legal_transition(
    current: JobStatus, target: JobStatus, *, mode: JobMode | None = None
) -> None:
    if not can_transition(current, target, mode=mode):
        raise IllegalJobTransition(current, target)


class OutputFormat(StrEnum):
    MP3 = "mp3"
    WAV = "wav"


_PIN_PROVIDERS = frozenset({"fake", "nllb", "ollama", "gemini", "groq", "openrouter"})


def _optional_pin_value(data: Mapping[str, Any], key: str) -> str | None:
    if key not in data or data[key] is None:
        return None
    text = str(data[key]).strip()
    return text or None


def _optional_stage(data: Mapping[str, Any]) -> str | None:
    raw = _optional_pin_value(data, "error_stage")
    if raw is None:
        return None
    try:
        return JobStatus(raw).value
    except ValueError:
        return None


def _document_format_from_mapping(data: Mapping[str, Any]) -> DocumentFormat | None:
    if "document_format" not in data or data["document_format"] is None:
        return None
    raw = str(data["document_format"]).strip()
    if not raw:
        return None
    return DocumentFormat(raw)


def _optional_source_name(data: Mapping[str, Any]) -> str | None:
    if "source_name" not in data or data["source_name"] is None:
        return None
    text = str(data["source_name"]).strip()
    return text or None


def _pin_from_mapping(data: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Return a complete pin, or ``(None, None)`` when either half is absent."""
    provider = _optional_pin_value(data, "translation_provider")
    model = _optional_pin_value(data, "translation_model")
    if provider is None or model is None:
        return None, None
    if provider not in _PIN_PROVIDERS:
        raise ValueError(f"translation_provider must be one of {sorted(_PIN_PROVIDERS)}")
    return provider, model


@dataclass(frozen=True)
class Job:
    id: str
    status: JobStatus
    source_language: str
    target_language: str
    voice: str | None
    speed: float
    output_format: OutputFormat
    output_bitrate_kbps: int
    chunk_current: int = 0
    chunk_total: int = 0
    error_type: ErrorType | None = None
    message: str | None = None
    translation_provider: str | None = None
    translation_model: str | None = None
    recovery_attempts: int = 0
    # Continuation bookkeeping. Omitted from ``to_dict`` when zero/false so old
    # status.json files stay valid. ``run_baseline_marker`` is the checkpoint
    # count at the start of the current worker run (timeout progress check).
    run_count: int = 0
    stalled_runs: int = 0
    progress_marker: int = 0
    run_baseline_marker: int = 0
    continue_requested: bool = False
    # RQ job id already handled for a hard timeout, so the second failure hook no-ops.
    handled_rq_id: str | None = None
    mode: JobMode = JobMode.TRANSLATE
    srt_timing: SrtTiming = SrtTiming.CONTINUOUS
    normalize_text: bool = False
    tts_engine: str | None = None
    # Pipeline status at the moment the job failed. Omitted until a failure is recorded.
    error_stage: str | None = None
    # Set when the user continues unfinished chapters with Edge. Omitted otherwise.
    edge_fallback_note: str | None = None
    # Translate-only output. Omitted from ``to_dict`` when unset so older
    # status.json files still load. ``line_total`` is the UI line count.
    document_format: DocumentFormat | None = None
    source_name: str | None = None
    line_total: int = 0

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("id is required")

        for name, value in (
            ("recovery_attempts", self.recovery_attempts),
            ("run_count", self.run_count),
            ("stalled_runs", self.stalled_runs),
            ("progress_marker", self.progress_marker),
            ("run_baseline_marker", self.run_baseline_marker),
            ("line_total", self.line_total),
        ):
            if value < 0:
                raise ValueError(f"{name} must be >= 0")
        if self.mode is JobMode.SUBTITLE and self.document_format is None:
            raise ValueError("document_format is required for subtitle jobs")

        provider = self.translation_provider
        model = self.translation_model
        if provider is None and model is None:
            return
        if provider is None or model is None:
            raise ValueError("translation pin requires both provider and model")
        if provider not in _PIN_PROVIDERS:
            raise ValueError(f"translation_provider must be one of {sorted(_PIN_PROVIDERS)}")
        if not model.strip():
            raise ValueError("translation_model must be non-empty")

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "chunk_current": self.chunk_current,
            "chunk_total": self.chunk_total,
            "error_type": self.error_type.value if self.error_type is not None else None,
            "id": self.id,
            "message": self.message,
            "mode": self.mode.value,
            "output_bitrate_kbps": self.output_bitrate_kbps,
            "output_format": self.output_format.value,
            "source_language": self.source_language,
            "speed": self.speed,
            "status": self.status.value,
            "target_language": self.target_language,
            "voice": self.voice,
        }
        if self.translation_provider is not None and self.translation_model is not None:
            payload["translation_model"] = self.translation_model
            payload["translation_provider"] = self.translation_provider
        if self.recovery_attempts > 0:
            payload["recovery_attempts"] = self.recovery_attempts
        if self.run_count > 0:
            payload["run_count"] = self.run_count
        if self.stalled_runs > 0:
            payload["stalled_runs"] = self.stalled_runs
        if self.progress_marker > 0:
            payload["progress_marker"] = self.progress_marker
        if self.run_baseline_marker > 0:
            payload["run_baseline_marker"] = self.run_baseline_marker
        if self.continue_requested:
            payload["continue_requested"] = True
        if self.handled_rq_id:
            payload["handled_rq_id"] = self.handled_rq_id
        if self.srt_timing is not SrtTiming.CONTINUOUS:
            payload["srt_timing"] = self.srt_timing.value
        if self.normalize_text:
            payload["normalize_text"] = True
        if self.tts_engine is not None:
            payload["tts_engine"] = self.tts_engine
        if self.error_stage is not None:
            payload["error_stage"] = self.error_stage
        if self.edge_fallback_note is not None:
            payload["edge_fallback_note"] = self.edge_fallback_note
        if self.document_format is not None:
            payload["document_format"] = self.document_format.value
        if self.source_name:
            payload["source_name"] = self.source_name
        if self.line_total > 0:
            payload["line_total"] = self.line_total
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Job:
        error_raw = data.get("error_type")
        message = data.get("message")
        voice = data.get("voice")
        provider, model = _pin_from_mapping(data)
        raw_mode = data.get("mode", JobMode.TRANSLATE.value)
        try:
            mode = JobMode(str(raw_mode))
        except ValueError:
            mode = JobMode.UNKNOWN
        try:
            srt_timing = SrtTiming(str(data.get("srt_timing", SrtTiming.CONTINUOUS.value)))
        except ValueError:
            srt_timing = SrtTiming.CONTINUOUS
        return cls(
            id=str(data["id"]),
            status=JobStatus(str(data["status"])),
            source_language=str(data["source_language"]),
            target_language=str(data["target_language"]),
            voice=str(voice) if voice else None,
            speed=float(data.get("speed", SPEED_DEFAULT)),
            output_format=OutputFormat(str(data["output_format"])),
            output_bitrate_kbps=int(data["output_bitrate_kbps"]),
            chunk_current=int(data.get("chunk_current", 0)),
            chunk_total=int(data.get("chunk_total", 0)),
            error_type=ErrorType(str(error_raw)) if error_raw else None,
            message=str(message) if message else None,
            translation_provider=provider,
            translation_model=model,
            recovery_attempts=int(data.get("recovery_attempts", 0)),
            run_count=int(data.get("run_count", 0)),
            stalled_runs=int(data.get("stalled_runs", 0)),
            progress_marker=int(data.get("progress_marker", 0)),
            run_baseline_marker=int(data.get("run_baseline_marker", 0)),
            continue_requested=data.get("continue_requested") is True,
            handled_rq_id=_optional_pin_value(data, "handled_rq_id"),
            mode=mode,
            srt_timing=srt_timing,
            normalize_text=data.get("normalize_text") is True,
            tts_engine=_optional_pin_value(data, "tts_engine"),
            error_stage=_optional_stage(data),
            edge_fallback_note=_optional_pin_value(data, "edge_fallback_note"),
            document_format=_document_format_from_mapping(data),
            source_name=_optional_source_name(data),
            line_total=int(data.get("line_total", 0)),
        )
