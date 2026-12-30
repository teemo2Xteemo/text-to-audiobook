from collections.abc import Callable, Mapping, Sequence, Set
from pathlib import Path
from typing import Any, Protocol

from app.domain.audio import AudioArtifact, ChapterMark, TTSSettings, Voice
from app.domain.cache import CacheStats
from app.domain.chapters import ChapterManifest, ChapterRequest
from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import Job, OutputFormat, QueueStats, QueueTask
from app.domain.languages import LanguageDetection
from app.domain.m4b import M4bState


class TranslationProvider(Protocol):
    async def translate(self, text: str, source_language: str, target_language: str) -> str: ...

    def supported_languages(self) -> Sequence[str]: ...


class NullTranslationProvider(TranslationProvider):
    async def translate(self, text: str, source_language: str, target_language: str) -> str:
        raise DomainError(
            ErrorType.PROVIDER_CONFIGURATION_ERROR,
            "translation is not supported in narrate mode",
        )

    def supported_languages(self) -> Sequence[str]:
        return ()

    def languages(self) -> set[str]:
        return set()


class TTSProvider(Protocol):
    async def synthesize(
        self, text: str, language: str, voice: str, settings: TTSSettings
    ) -> AudioArtifact: ...

    def voices_for(self, language: str) -> Sequence[Voice]: ...

    def languages(self) -> set[str]: ...

    def all_voices(self) -> Sequence[Voice]: ...


class NarrationProcessor(Protocol):
    def process(self, text: str, language: str) -> str: ...


class TextNormalizer(Protocol):
    """Rewrites text for speech (numbers, dates, abbreviations) without translating."""

    async def normalize(self, text: str, language: str) -> str: ...


class LanguageDetector(Protocol):
    async def detect(self, text: str) -> LanguageDetection: ...

    async def detect_candidates(self, text: str) -> list[tuple[str, float]]: ...


class JobStore(Protocol):
    async def save(self, job: Job) -> None: ...

    async def get(self, job_id: str) -> Job | None: ...

    async def delete(self, job_id: str) -> None: ...

    async def list_ids(self) -> Sequence[str]: ...


class DiskJobStore(Protocol):
    """Direct on-disk ``status.json`` access for crash recovery and retry FSM transitions."""

    async def save_job(self, job: Job) -> None: ...

    async def get_job(self, job_id: str) -> Job | None: ...

    async def list_job_ids(self) -> Sequence[str]: ...


class JobQueue(Protocol):
    async def enqueue(
        self,
        job_id: str,
        *,
        run_count: int = 0,
        keep_running: bool = False,
    ) -> None: ...

    async def enqueue_chapters(
        self, job_id: str, *, meta: Mapping[str, object] | None = None
    ) -> None:
        """``meta`` comes back with the task when it fails."""
        ...

    async def enqueue_m4b(self, job_id: str) -> None: ...

    async def live_tasks(self) -> Set[tuple[QueueTask, str]]:
        """Every (task, job id) that waits in the queue or that a live worker runs."""
        ...


class SourceTextStorage(Protocol):
    async def write_source(self, job_id: str, text: str) -> None: ...

    async def read_source(self, job_id: str) -> str: ...

    async def delete_job(self, job_id: str) -> None: ...


class AudioProcessor(Protocol):
    async def normalize(
        self,
        source: Path,
        destination: Path,
        *,
        output_format: OutputFormat,
        bitrate_kbps: int,
        full_encode: bool = False,
    ) -> AudioArtifact: ...

    async def merge(
        self,
        sources: Sequence[Path],
        destination: Path,
        *,
        output_format: OutputFormat,
        bitrate_kbps: int,
    ) -> AudioArtifact: ...

    async def get_duration_ms(self, path: Path) -> int: ...

    async def generate_silence(
        self,
        duration_ms: int,
        destination: Path,
        *,
        output_format: OutputFormat,
        bitrate_kbps: int,
    ) -> AudioArtifact: ...

    async def adjust_tempo(
        self,
        source: Path,
        destination: Path,
        factor: float,
        *,
        output_format: OutputFormat,
        bitrate_kbps: int,
    ) -> AudioArtifact: ...

    async def export_m4b(
        self,
        sources: Sequence[Path],
        chapters: Sequence[ChapterMark],
        destination: Path,
        *,
        title: str,
        bitrate_kbps: int,
        timeout_seconds: float,
        on_progress: Callable[[float], None] | None = None,
    ) -> AudioArtifact: ...


class ArtifactCache(Protocol):
    """Content-addressed translation/TTS blobs. Not a job-status GET cache."""

    def get(self, operation: str, key: str, destination: Path) -> bool: ...

    def put(self, operation: str, key: str, source: Path) -> None: ...


class QueueStatsReader(Protocol):
    def read(self) -> Mapping[str, QueueStats] | None:
        """Live workers and waiting tasks per queue, or ``None`` when the queue is down."""
        ...


class CacheStatsReader(Protocol):
    def stats(self) -> CacheStats | None:
        """Totals for the shared artifact cache, or ``None`` when they are unavailable."""
        ...


class ChapterManifestStore(Protocol):
    """Workspace-scoped ``chapters.json``. The API reads; the worker writes."""

    def load(self) -> ChapterManifest | None: ...

    def save(self, manifest: ChapterManifest) -> None: ...


class ChapterRequestStore(Protocol):
    """Workspace-scoped chapter retries. The API adds them; the worker removes them."""

    def list(self) -> list[ChapterRequest]: ...

    def save(self, request: ChapterRequest) -> None: ...

    def remove(self, ordinal: int) -> None: ...


class M4bStateStore(Protocol):
    """Workspace-scoped state of the M4B export."""

    def load(self) -> M4bState: ...

    def save(self, state: M4bState) -> None: ...


class CheckpointStorage(Protocol):
    """Workspace-scoped ``checkpoint.json`` storage port."""

    def load_raw(self) -> list[Any]: ...

    def save_raw(self, entries: list[dict[str, str]]) -> None: ...

    def relative(self, artifact: Path) -> str: ...

    def resolve(self, artifact_path: str) -> Path: ...
