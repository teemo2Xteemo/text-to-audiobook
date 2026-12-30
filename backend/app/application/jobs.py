from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence, Set
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from app.application.capabilities import engine_available, engine_label, refresh_engine_voices
from app.application.m4b_export import book_title, m4b_path
from app.application.pipeline.chapter_retry import (
    failed_chapters_summary,
    is_failed_chapters_message,
    record_chapter_error,
)
from app.application.pipeline.checkpoint import CheckpointStore
from app.application.pipeline.edge_fallback import (
    EDGE_ENGINE,
    continuation_warning,
    is_tts_engine_failure,
    retarget_unfinished_chapters,
    stamp_edge_on_unfinished,
)
from app.application.pipeline.parse import is_srt_document, strip_srt
from app.application.pipeline.parse_srt import find_unreadable_timecode
from app.application.pipeline.subtitle_formats import detect_document_format
from app.application.pipeline.tts import resolve_voice
from app.domain.audio import SPEED_DEFAULT, ensure_valid_speed
from app.domain.chapters import (
    ChapterManifest,
    ChapterRequest,
    ChapterStatus,
    chapter_disk_name,
    display_filename,
)
from app.domain.errors import ConflictError, DomainError, ErrorType, NotFoundError
from app.domain.jobs import (
    Job,
    JobMode,
    JobStatus,
    OutputFormat,
    QueueTask,
    SrtTiming,
    assert_legal_transition,
    is_terminal,
)
from app.domain.languages import AUTO_SOURCE_LANGUAGE, ensure_valid_languages
from app.domain.m4b import M4bState, M4bStatus, chapters_signature
from app.domain.ports import (
    ChapterManifestStore,
    ChapterRequestStore,
    CheckpointStorage,
    DiskJobStore,
    JobQueue,
    JobStore,
    LanguageDetector,
    M4bStateStore,
    SourceTextStorage,
    TTSProvider,
)
from app.domain.subtitles import SUBTITLE_FORMATS, DocumentFormat
from app.domain.translation_profile import TranslationProfile

logger = logging.getLogger(__name__)
# Crashes in a row that left the chapter requests exactly as they were.
_MAX_STUCK_CHAPTER_RUNS = 3


@dataclass(frozen=True)
class CreateJobCommand:
    source_language: str
    target_language: str
    text: str
    voice: str | None = None
    speed: float = SPEED_DEFAULT
    output_format: str = OutputFormat.MP3.value
    translation_profile_id: str | None = None
    mode: JobMode = JobMode.TRANSLATE
    srt_timing: SrtTiming = SrtTiming.CONTINUOUS
    normalize_text: bool = False
    tts_engine: str | None = None
    document_format: str | None = None
    source_filename: str | None = None


class JobService:
    def __init__(
        self,
        *,
        jobs: JobStore,
        source_storage: SourceTextStorage,
        queue: JobQueue,
        output_bitrate_kbps: int,
        storage_path: Path,
        disk_jobs: DiskJobStore | None = None,
        max_recovery_attempts: int = 3,
        max_stalled_runs: int = 3,
        max_job_runs: int = 500,
        progress_marker_reader: Callable[[str], int] | None = None,
        translation_provider: str = "fake",
        translation_model: str = "fake",
        available_profiles: Sequence[TranslationProfile] | None = None,
        tts: TTSProvider | None = None,
        detector: LanguageDetector | None = None,
        language_confirm_threshold: float = 0.70,
        text_normalization_available: bool = False,
        tts_engines: Mapping[str, TTSProvider | None] | None = None,
        default_tts_engine: str = "fake",
        chapter_manifest_factory: Callable[[Path], ChapterManifestStore] | None = None,
        fallback_engine: str = EDGE_ENGINE,
        fallback_scope: str = "chapter",
        checkpoint_storage_factory: Callable[[Path], CheckpointStorage] | None = None,
        chapter_requests_factory: Callable[[Path], ChapterRequestStore] | None = None,
        m4b_state_factory: Callable[[Path], M4bStateStore] | None = None,
    ) -> None:
        self._jobs = jobs
        self._source_storage = source_storage
        self._queue = queue
        self._output_bitrate_kbps = output_bitrate_kbps
        self._storage_path = storage_path
        self._disk_jobs: DiskJobStore = (
            disk_jobs if disk_jobs is not None else _JobStoreDiskAdapter(jobs)
        )
        self._max_recovery_attempts = max_recovery_attempts
        self._max_stalled_runs = max_stalled_runs
        self._max_job_runs = max_job_runs
        self._progress_marker_reader = progress_marker_reader
        self._translation_provider = translation_provider
        self._translation_model = translation_model
        self._available_profiles = (
            list(available_profiles) if available_profiles is not None else []
        )
        self._tts = tts
        self._tts_engines = tts_engines if tts_engines is not None else {default_tts_engine: tts}
        self._default_tts_engine = default_tts_engine
        self._detector = detector
        self._language_confirm_threshold = language_confirm_threshold
        self._text_normalization_available = text_normalization_available
        self._chapter_manifest_factory = chapter_manifest_factory
        self._fallback_engine = fallback_engine.strip().lower()
        self._fallback_scope = fallback_scope.strip().lower()
        self._checkpoint_storage_factory = checkpoint_storage_factory
        self._chapter_requests_factory = chapter_requests_factory
        self._m4b_state_factory = m4b_state_factory

    async def create(self, command: CreateJobCommand) -> Job:
        source_language = command.source_language.strip()
        target_language = command.target_language.strip()
        subtitle = command.mode is JobMode.SUBTITLE
        if not subtitle:
            ensure_valid_speed(command.speed)
        # A long story takes seconds to scan, and the API serves everybody on this loop.
        text, detected_format = await asyncio.to_thread(_read_story, command)
        if subtitle:
            output_format = OutputFormat.MP3
            voice = None
            tts_engine = None
            speed = SPEED_DEFAULT
        else:
            output_format = _parse_output_format(command.output_format)
            voice = command.voice.strip() if command.voice and command.voice.strip() else None
            tts_engine = (command.tts_engine or "").strip().lower() or None
            speed = command.speed
        tts = self._tts
        if not subtitle and tts_engine is not None:
            if tts_engine not in self._tts_engines:
                raise DomainError(
                    ErrorType.INVALID_INPUT, f"tts_engine is not enabled: {tts_engine[:32]}"
                )
            pinned = self._tts_engines[tts_engine]
            if pinned is None:
                raise DomainError(
                    ErrorType.PROVIDER_CONFIGURATION_ERROR,
                    f"{engine_label(tts_engine)} is not available right now",
                )
            tts = pinned
        if not subtitle and tts is not None:
            # Before the preflight, which would otherwise judge by the capabilities backoff.
            await refresh_engine_voices(tts, backoff_seconds=0)
        if not subtitle and tts is not None and tts_engine is not None:
            # Unpinned jobs keep today's behavior: no preflight.
            if not await engine_available(tts):
                raise DomainError(
                    ErrorType.PROVIDER_CONFIGURATION_ERROR,
                    f"{engine_label(tts_engine)} is not available right now",
                )
        if command.normalize_text and command.mode is not JobMode.NARRATE and not subtitle:
            # Translate already runs an LLM; a second rewrite would also stretch SRT timing.
            raise DomainError(
                ErrorType.INVALID_INPUT, "normalize_text is only supported in narrate mode"
            )
        if command.normalize_text and not subtitle and not self._text_normalization_available:
            raise DomainError(
                ErrorType.PROVIDER_CONFIGURATION_ERROR,
                "text normalization is not configured on this server",
            )

        if command.mode == JobMode.NARRATE:
            if (
                command.translation_profile_id is not None
                and command.translation_profile_id.strip()
            ):
                raise DomainError(
                    ErrorType.INVALID_INPUT,
                    "translation profile not permitted in narrate mode",
                )

            if not source_language or source_language == AUTO_SOURCE_LANGUAGE:
                if self._detector is not None:
                    sample = strip_srt(text[:8192]) if is_srt_document(text[:8192]) else text[:8192]
                    detection = await self._detector.detect(sample[:8192])
                    if detection.confidence < self._language_confirm_threshold:
                        msg = (
                            f"Language detection confidence ({detection.confidence:.2f}) "
                            f"is below threshold ({self._language_confirm_threshold:.2f}); "
                            "please specify language explicitly"
                        )
                        raise DomainError(ErrorType.INVALID_INPUT, msg)
                    resolved_source = detection.language_code
                else:
                    raise DomainError(
                        ErrorType.INVALID_INPUT,
                        "auto language detection unavailable",
                    )
            else:
                resolved_source = source_language

            if (
                target_language
                and target_language != AUTO_SOURCE_LANGUAGE
                and target_language != resolved_source
            ):
                raise DomainError(
                    ErrorType.INVALID_INPUT,
                    "target_language must match source_language in narrate mode",
                )

            resolved_target = resolved_source

            if tts is not None:
                resolved_voice = resolve_voice(tts, resolved_source, voice)
            else:
                resolved_voice = voice

            translation_provider = None
            translation_model = None
            source_language = resolved_source
            target_language = resolved_target
            voice = resolved_voice
        else:
            if not subtitle and command.srt_timing is not SrtTiming.CONTINUOUS:
                # Translate mode always voices subtitles on their cue timeline.
                raise DomainError(
                    ErrorType.INVALID_INPUT, "srt_timing is only supported in narrate mode"
                )
            ensure_valid_languages(source_language, target_language)
            if not subtitle and tts is not None and (voice is not None or tts_engine is not None):
                # A pinned engine must cover the target language before we pay for translation.
                checked = resolve_voice(tts, target_language, voice)
                if voice is not None:
                    voice = checked

            profile_id = (
                command.translation_profile_id.strip()
                if command.translation_profile_id and command.translation_profile_id.strip()
                else None
            )
            matched = None
            if profile_id is not None:
                matched = next(
                    (p for p in self._available_profiles if p.id == profile_id),
                    None,
                )
                if matched is None:
                    trunc_id = profile_id[:64]
                    raise DomainError(
                        ErrorType.INVALID_INPUT,
                        f"unknown translation_profile_id: {trunc_id}",
                    )
                translation_provider = matched.provider
                translation_model = matched.model
            else:
                translation_provider = self._translation_provider
                translation_model = self._translation_model
                matched = next(
                    (p for p in self._available_profiles if p.is_default),
                    None,
                )

            if matched is not None and matched.supported_languages:
                if (
                    source_language != AUTO_SOURCE_LANGUAGE
                    and source_language not in matched.supported_languages
                ):
                    raise DomainError(
                        ErrorType.UNSUPPORTED_LANGUAGE,
                        (
                            f"source language '{source_language}' is not supported "
                            f"by translation profile '{matched.id}'"
                        ),
                    )
                if target_language not in matched.supported_languages:
                    raise DomainError(
                        ErrorType.UNSUPPORTED_LANGUAGE,
                        (
                            f"target language '{target_language}' is not supported "
                            f"by translation profile '{matched.id}'"
                        ),
                    )

        if command.mode is not JobMode.SUBTITLE and command.document_format:
            raise DomainError(
                ErrorType.INVALID_INPUT, "document_format is only supported in subtitle mode"
            )
        document_format: DocumentFormat | None = None
        source_name = sanitize_source_name(command.source_filename)
        if subtitle:
            if detected_format in SUBTITLE_FORMATS:
                document_format = detected_format
            else:
                document_format = _parse_document_format(command.document_format)

        job_id = str(uuid.uuid4())
        job = Job(
            id=job_id,
            status=JobStatus.QUEUED,
            source_language=source_language,
            target_language=target_language,
            voice=voice,
            speed=speed,
            output_format=output_format,
            output_bitrate_kbps=self._output_bitrate_kbps,
            translation_provider=translation_provider,
            translation_model=translation_model,
            mode=command.mode,
            srt_timing=SrtTiming.CONTINUOUS if subtitle else command.srt_timing,
            normalize_text=False if subtitle else command.normalize_text,
            tts_engine=tts_engine,
            document_format=document_format,
            source_name=source_name,
        )
        try:
            await self._source_storage.write_source(job_id, text)
            await self._jobs.save(job)
            await self._queue.enqueue(job_id)
        except DomainError:
            await self._cleanup(job_id)
            raise
        except Exception as exc:
            await self._cleanup(job_id)
            raise DomainError(ErrorType.STORAGE_FAILED, "failed to persist job") from exc

        logger.info(
            "job_enqueued",
            extra={
                "job_id": job.id,
                "mode": job.mode.value,
                "source_language": job.source_language,
                "status": job.status.value,
                "target_language": job.target_language,
                "translation_model": job.translation_model,
                "translation_provider": job.translation_provider,
            },
        )
        return job

    async def get(self, job_id: str) -> Job | None:
        return await self._jobs.get(job_id)

    async def mark_failed(self, job_id: str, error_type: ErrorType, message: str) -> Job | None:
        """Mark a non-terminal job FAILED from filesystem ``status.json``.

        RQ timeout-kill never reaches ``PipelineOrchestrator._fail``. Without this
        hop, GET polling stays on a non-terminal status (or boot recover silently
        re-enqueues). No-op when the job is missing or already terminal.
        """
        job = await self._filesystem().get_job(job_id)
        if job is None:
            logger.warning("job_fail_missing", extra={"job_id": job_id, "chunk_id": None})
            return None
        if is_terminal(job.status):
            logger.info(
                "job_fail_skipped",
                extra={"job_id": job.id, "chunk_id": None, "status": job.status.value},
            )
            return job
        assert_legal_transition(job.status, JobStatus.FAILED)
        job = replace(
            job,
            status=JobStatus.FAILED,
            error_type=error_type,
            message=message,
            error_stage=job.status.value,
        )
        await self._jobs.save(job)
        logger.info(
            "job_failed",
            extra={
                "chunk_id": None,
                "error_type": error_type.value,
                "job_id": job.id,
                "status": job.status.value,
            },
        )
        return job

    async def retry(self, job_id: str) -> Job:
        """Re-queue a FAILED job from filesystem ``status.json`` only.

        DualWrite.get prefers filesystem; retry still reads ``status.json``
        directly so HTTP 202/409 follow the on-disk FSM without cache refresh.
        """
        job = await self._filesystem().get_job(job_id)
        if job is None:
            raise NotFoundError("job not found")
        if job.status is not JobStatus.FAILED:
            raise ConflictError("job cannot be retried")
        self._reject_while_chapters_run(job_id)
        assert_legal_transition(job.status, JobStatus.QUEUED)
        failed, job = job, _fresh_run(job)
        await self._jobs.save(job)
        await self._enqueue_or_restore(job, failed)
        logger.info(
            "job_retried",
            extra={
                "job_id": job.id,
                "source_language": job.source_language,
                "status": job.status.value,
                "target_language": job.target_language,
            },
        )
        return job

    async def retry_chapter(
        self, job_id: str, ordinal: int, *, force: bool = False, retranslate: bool = False
    ) -> Job:
        """Accept a retry of one chapter. The job keeps its status while that runs.

        ``force`` reads a ready chapter again. Its current audio stays available
        until the new file is complete. Without it, a ready chapter whose merge
        failed is only merged into the book again.
        """
        job = await self._filesystem().get_job(job_id)
        if job is None:
            raise NotFoundError("job not found")
        manifest = self.load_chapter_manifest(job_id)
        record = None if manifest is None else manifest.by_ordinal(ordinal)
        requests = self._chapter_requests(job_id)
        if record is None or requests is None:
            raise NotFoundError("chapter not found")
        if not is_terminal(job.status):
            raise ConflictError("job is still running")
        if record.status is ChapterStatus.READY and not force and not record.merge_failed:
            raise ConflictError("chapter is already ready")
        # A second click keeps the request that may already be running.
        if ordinal not in {item.ordinal for item in requests.list()}:
            requests.save(
                ChapterRequest(ordinal=ordinal, force=force, retranslate=force and retranslate)
            )
        await self.enqueue_chapters(job_id)
        logger.info(
            "chapter_retry_enqueued",
            extra={"job_id": job_id, "chunk_id": None, "ordinal": ordinal, "force": force},
        )
        return job

    async def enqueue_chapters(self, job_id: str) -> None:
        await self._queue.enqueue_chapters(job_id)

    async def resume_chapters(self, job_id: str) -> bool:
        """Queue the chapter retries that a stopped worker left behind."""
        if not self.waiting_chapters(job_id):
            return False
        await self.enqueue_chapters(job_id)
        return True

    async def continue_chapters(self, job_id: str, meta: Mapping[str, object]) -> None:
        """Queue the waiting retries again after a run crashed, a bounded number of times.

        A run counts itself on the request before it works. If the requests look the
        same as after the previous crash, that count could not be written either.
        """
        store = self._chapter_requests(job_id)
        waiting = [] if store is None else store.list()
        if store is None or not waiting:
            return
        state = ",".join(f"{item.ordinal}:{item.stalled_runs}" for item in waiting)
        stuck = int(str(meta.get("stuck") or 0)) + 1 if meta.get("state") == state else 0
        if stuck < _MAX_STUCK_CHAPTER_RUNS:
            await self._queue.enqueue_chapters(job_id, meta={"state": state, "stuck": stuck})
            return
        logger.error("chapter_retry_given_up", extra={"job_id": job_id, "chunk_id": None})
        manifests = self._chapter_manifest_factory
        for request in waiting:
            store.remove(request.ordinal)
            if manifests is None:
                continue
            with suppress(DomainError):  # The disk may still be full.
                record_chapter_error(
                    manifests(self._job_directory(job_id)),
                    request.ordinal,
                    ErrorType.WORKER_FAILED,
                    "the worker could not start this chapter",
                )

    async def _resume_exports(self, job_id: str) -> bool:
        """Work on a finished job that a stopped worker or a lost queue left behind."""
        resumed = await self.resume_chapters(job_id)
        if not self._m4b_is_building(job_id):
            return resumed
        await self._queue.enqueue_m4b(job_id)
        return True

    def _m4b_is_building(self, job_id: str) -> bool:
        if self._m4b_state_factory is None:
            return False
        return self._m4b_store(job_id).load().status is M4bStatus.BUILDING

    def waiting_chapters(self, job_id: str) -> set[int]:
        requests = self._chapter_requests(job_id)
        return set() if requests is None else {item.ordinal for item in requests.list()}

    async def settle_after_chapters(self, job_id: str) -> None:
        """Finish a failed job once its last chapter is ready, or refresh its message."""
        job = await self._filesystem().get_job(job_id)
        manifest = self.load_chapter_manifest(job_id)
        if job is None or manifest is None or job.status is not JobStatus.FAILED:
            return
        total, ready, _ = manifest.counts()
        if ready == total:
            await self.retry(job_id)
            return
        summary = failed_chapters_summary(manifest)
        if summary is None or not is_failed_chapters_message(job.message):
            return
        error_type, message, stage = summary
        await self._jobs.save(
            replace(job, error_type=error_type, message=message, error_stage=stage)
        )

    async def request_m4b(self, job_id: str) -> M4bState:
        """Queue an M4B build, unless one is running or the file is current."""
        view = await self.m4b_view(job_id)
        if view.status in {M4bStatus.BUILDING, M4bStatus.READY}:
            return view
        manifest = self.load_chapter_manifest(job_id)
        if manifest is None:
            raise ConflictError("job has no chapters")
        total, ready, _ = manifest.counts()
        if ready < total:
            raise ConflictError("not every chapter is ready")
        store = self._m4b_store(job_id)
        building = M4bState(M4bStatus.BUILDING)
        store.save(building)
        try:
            await self._queue.enqueue_m4b(job_id)
        except Exception:
            self.fail_m4b(job_id, "failed to enqueue the M4B build")
            raise
        return building

    async def m4b_view(self, job_id: str) -> M4bState:
        """The stored state, with a finished file checked against the chapters."""
        if await self._filesystem().get_job(job_id) is None:
            raise NotFoundError("job not found")
        state = self._m4b_store(job_id).load()
        if state.status is not M4bStatus.READY:
            return state
        if not self.m4b_file(job_id).is_file():
            return M4bState(M4bStatus.ABSENT)
        manifest = self.load_chapter_manifest(job_id)
        if manifest is None or chapters_signature(manifest) != state.signature:
            return replace(state, status=M4bStatus.STALE)
        return state

    def fail_m4b(self, job_id: str, message: str) -> None:
        store = self._m4b_store(job_id)
        if store.load().status is M4bStatus.BUILDING:
            store.save(M4bState(M4bStatus.FAILED, message=message))

    def m4b_file(self, job_id: str) -> Path:
        return m4b_path(self._job_directory(job_id))

    def m4b_download_name(self, job: Job) -> str:
        return self.download_name(job, ".m4b")

    def _m4b_store(self, job_id: str) -> M4bStateStore:
        if self._m4b_state_factory is None:
            raise DomainError(ErrorType.PROVIDER_CONFIGURATION_ERROR, "M4B export is not set up")
        return self._m4b_state_factory(self._job_directory(job_id))

    def _chapter_requests(self, job_id: str) -> ChapterRequestStore | None:
        factory = self._chapter_requests_factory
        directory = self._job_directory(job_id)
        return factory(directory) if factory is not None and directory.is_dir() else None

    def _reject_while_chapters_run(self, job_id: str) -> None:
        # A job run that finds the lock taken gives up, and the job would stay queued.
        if self.waiting_chapters(job_id) or self._is_job_locked(job_id):
            raise ConflictError("a chapter is still being generated")

    def edge_fallback_offered(self) -> bool:
        """True when the explicit per-chapter Edge button is enabled. Never automatic."""
        return self._fallback_scope == "chapter" and self._fallback_engine == EDGE_ENGINE

    def edge_continue_view(
        self, job: Job, manifest: ChapterManifest | None
    ) -> tuple[bool, str | None]:
        """Button flag and the warning already stored, or the warning the button would show."""
        warning = job.edge_fallback_note
        # Do not take the job lock here. Status polls are frequent, and an
        # exclusive lock would make a worker that is starting skip the run.
        if not self.edge_fallback_offered():
            return False, warning
        if _edge_continue_already_queued(job):
            return False, warning
        if not _edge_continue_eligible(job, default_engine=self._default_tts_engine):
            return False, warning
        return True, warning or continuation_warning(manifest)

    async def continue_with_edge(self, job_id: str) -> Job:
        """Re-pin unfinished audio to Edge and enqueue a new run.

        Ready chapter files stay. A second click while that run is queued returns
        the same job and does not drop checkpoints again. A worker that still
        holds the job lock is rejected.
        """
        job = await self._filesystem().get_job(job_id)
        if job is None:
            raise NotFoundError("job not found")
        if _edge_continue_already_queued(job):
            return job
        if not self.edge_fallback_offered():
            raise ConflictError("edge fallback is not enabled")
        self._reject_unless_edge_continue(job)
        if self.waiting_chapters(job_id):
            raise ConflictError("a chapter is still being generated")
        voice = await self._edge_voice_for(job)
        previous = ""
        with self._exclusive_job_lock(job_id) as held:
            if not held:
                fresh = await self._filesystem().get_job(job_id)
                if fresh is not None and _edge_continue_already_queued(fresh):
                    return fresh
                raise ConflictError("job is still running")
            current = await self._filesystem().get_job(job_id)
            if current is None:
                raise NotFoundError("job not found")
            if _edge_continue_already_queued(current):
                return current
            self._reject_unless_edge_continue(current)
            previous = _effective_engine(current, self._default_tts_engine)
            # Drop old-engine audio before the pin changes. The Edge label on
            # the manifest is written after that save, so a crash cannot leave
            # "edge" on chapters while the job is still pinned to Fish.
            warning = self._retarget_for_edge(current, previous)
            assert_legal_transition(current.status, JobStatus.QUEUED)
            queued = _fresh_run(
                current,
                tts_engine=EDGE_ENGINE,
                voice=voice,
                edge_fallback_note=warning,
            )
            await self._jobs.save(queued)
            self._stamp_edge_chapters(queued)
        # The audio is already retargeted, so only the failure comes back, not the old engine.
        failed = replace(
            current,
            tts_engine=queued.tts_engine,
            voice=queued.voice,
            edge_fallback_note=queued.edge_fallback_note,
        )
        await self._enqueue_or_restore(queued, failed)
        logger.info(
            "job_continue_with_edge",
            extra={
                "chunk_id": None,
                "job_id": queued.id,
                "previous_engine": previous,
                "status": queued.status.value,
            },
        )
        return queued

    def _reject_unless_edge_continue(self, job: Job) -> None:
        if _edge_continue_eligible(job, default_engine=self._default_tts_engine):
            return
        if _effective_engine(job, self._default_tts_engine) == EDGE_ENGINE:
            raise ConflictError("job already uses Edge")
        if job.status is JobStatus.FAILED and not is_tts_engine_failure(job):
            raise ConflictError("job did not fail because of the voice engine")
        raise ConflictError("job cannot continue with Edge")

    async def _edge_voice_for(self, job: Job) -> str:
        edge = self._tts_engines.get(EDGE_ENGINE)
        if edge is None or not await engine_available(edge):
            raise DomainError(
                ErrorType.PROVIDER_CONFIGURATION_ERROR,
                "Edge is not available right now",
            )
        await refresh_engine_voices(edge, backoff_seconds=0)
        try:
            return resolve_voice(edge, job.target_language, None)
        except DomainError as exc:
            raise DomainError(
                ErrorType.UNSUPPORTED_LANGUAGE,
                "Edge has no voice for this language",
            ) from exc

    def _retarget_for_edge(self, job: Job, previous_engine: str) -> str:
        workspace = self._job_directory(job.id)
        store = None
        if self._chapter_manifest_factory is not None and workspace.is_dir():
            store = self._chapter_manifest_factory(workspace)
        factory = self._checkpoint_storage_factory
        if factory is None or not workspace.is_dir():
            return continuation_warning(store.load() if store is not None else None)
        checkpoints = CheckpointStore(storage=factory(workspace))
        return retarget_unfinished_chapters(
            workspace=workspace,
            job=job,
            manifest_store=store,
            checkpoints=checkpoints,
            previous_engine=previous_engine,
        )

    def _stamp_edge_chapters(self, job: Job) -> None:
        factory = self._chapter_manifest_factory
        workspace = self._job_directory(job.id)
        if factory is None or not workspace.is_dir():
            return
        stamp_edge_on_unfinished(factory(workspace))

    @contextmanager
    def _exclusive_job_lock(self, job_id: str) -> Iterator[bool]:
        """Non-blocking lock. Yields False when a worker still owns the job."""
        if fcntl is None:
            yield True
            return
        directory = self._job_directory(job_id)
        directory.mkdir(parents=True, exist_ok=True)
        lock_path = directory / ".lock"
        handle = lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()

    async def continue_if_requested(self, job_id: str) -> Job | None:
        """Re-enqueue a yielded job under a new RQ id.

        The success callback runs while the yielding RQ job is still ``started``.
        A new id (``process-{id}-r{run_count}``) keeps the worker's later
        ``finished`` / ``EXPIRE`` bookkeeping off the continuation. Chunk counters
        stay as they are.
        """
        job = await self._filesystem().get_job(job_id)
        if job is None or is_terminal(job.status) or not job.continue_requested:
            return job
        blocked = self._continuation_blocked(job)
        if blocked is not None:
            return await self.mark_failed(job.id, ErrorType.TIMEOUT, blocked)
        yielded = job
        job = replace(
            job,
            run_count=job.run_count + 1,
            continue_requested=False,
            run_baseline_marker=job.progress_marker,
        )
        await self._jobs.save(job)
        await self._enqueue_or_restore(job, yielded, keep_running=True)
        logger.info(
            "job_continued",
            extra={
                "chunk_id": None,
                "job_id": job.id,
                "run_count": job.run_count,
                "status": job.status.value,
            },
        )
        return job

    async def continue_after_timeout(
        self,
        job_id: str,
        *,
        timeout_seconds: int,
        rq_job_id: str | None = None,
    ) -> Job | None:
        """Re-enqueue a timed-out run that moved the checkpoint marker. Otherwise fail it.

        RQ invokes both ``on_failure`` and the worker exception handler for one
        timeout. The second call must not undo the first: once ``rq_job_id`` is
        recorded, later calls return the job unchanged.
        """
        job = await self._filesystem().get_job(job_id)
        if job is None:
            return None
        if rq_job_id and job.handled_rq_id == rq_job_id:
            logger.info(
                "job_timeout_already_handled",
                extra={"chunk_id": None, "job_id": job.id, "rq_job_id": rq_job_id},
            )
            return job
        if is_terminal(job.status):
            return job
        live_marker = self._live_progress_marker(job)
        if live_marker <= job.run_baseline_marker:
            if rq_job_id:
                job = replace(job, handled_rq_id=rq_job_id)
                await self._jobs.save(job)
            return await self.mark_failed(
                job.id,
                ErrorType.TIMEOUT,
                f"job exceeded the worker timeout ({timeout_seconds}s)",
            )
        blocked = self._continuation_blocked(job)
        if blocked is not None:
            if rq_job_id:
                job = replace(job, handled_rq_id=rq_job_id)
                await self._jobs.save(job)
            return await self.mark_failed(job.id, ErrorType.TIMEOUT, blocked)
        stopped = job
        job = replace(
            job,
            progress_marker=live_marker,
            run_count=job.run_count + 1,
            continue_requested=False,
            stalled_runs=0,
            recovery_attempts=0,
            run_baseline_marker=live_marker,
            handled_rq_id=rq_job_id,
        )
        await self._jobs.save(job)
        await self._enqueue_or_restore(job, stopped, keep_running=True)
        logger.info(
            "job_continued",
            extra={
                "chunk_id": None,
                "job_id": job.id,
                "reason": "timeout",
                "run_count": job.run_count,
                "status": job.status.value,
            },
        )
        return job

    def _live_progress_marker(self, job: Job) -> int:
        reader = self._progress_marker_reader
        if reader is None:
            return job.progress_marker
        try:
            return max(job.progress_marker, reader(job.id))
        except Exception:
            logger.warning(
                "job_progress_marker_unreadable",
                extra={"chunk_id": None, "job_id": job.id},
            )
            return job.progress_marker

    def _continuation_blocked(self, job: Job) -> str | None:
        if job.stalled_runs >= self._max_stalled_runs:
            return f"no progress in {self._max_stalled_runs} consecutive runs"
        if job.run_count >= self._max_job_runs:
            return f"job exceeded max runs ({self._max_job_runs})"
        return None

    async def recover_in_progress(self) -> list[str]:
        """Re-enqueue non-terminal jobs from filesystem ``status.json`` only.

        DualWrite.get prefers filesystem; recover still reads ``status.json``
        directly so crash recovery follows the on-disk FSM without cache refresh.
        """
        filesystem = self._filesystem()
        recovered: list[str] = []
        for job_id in await filesystem.list_job_ids():
            try:
                job = await filesystem.get_job(job_id)
            except DomainError:
                logger.warning(
                    "job_recover_skipped",
                    extra={"job_id": job_id, "chunk_id": None},
                )
                continue
            if job is None:
                continue
            if is_terminal(job.status):
                if await self._resume_exports(job_id):
                    recovered.append(job_id)
                continue
            if self._is_job_locked(job.id):
                logger.info(
                    "job_recover_skipped_locked",
                    extra={"job_id": job.id, "chunk_id": None},
                )
                continue
            if await self._recover(job, count=job.status is not JobStatus.QUEUED):
                recovered.append(job.id)
        return recovered

    async def reconcile(self, suspects: Set[str]) -> frozenset[str]:
        """Queue again the work that Redis or a dead worker lost, while the others keep running.

        Returns the jobs that look lost now, for the next call. Only a job that also
        looked lost last time is queued: a job is saved a moment before it is queued,
        and a worker takes it off the queue a moment before it locks it.
        """
        live = await self._queue.live_tasks()
        filesystem = self._filesystem()
        lost: set[str] = set()
        for job_id in await filesystem.list_job_ids():
            try:
                job = await filesystem.get_job(job_id)
                tasks = set() if job is None else self._lost_tasks(job, live)
                if job is None or not tasks:
                    continue
                if job_id not in suspects:
                    lost.add(job_id)
                    continue
                logger.warning(
                    "job_work_lost",
                    extra={"job_id": job_id, "chunk_id": None, "stage": job.status.value},
                )
                await self._requeue_lost(job, tasks)
            except Exception:
                logger.exception("job_reconcile_failed", extra={"job_id": job_id, "chunk_id": None})
        return frozenset(lost)

    def _lost_tasks(self, job: Job, live: Set[tuple[QueueTask, str]]) -> set[QueueTask]:
        """Work that is stored on disk but that no queue entry or lock holder does."""
        wanted: set[QueueTask] = set()
        if not is_terminal(job.status):
            wanted.add(QueueTask.PROCESS)
        else:
            if self.waiting_chapters(job.id):
                wanted.add(QueueTask.CHAPTERS)
            if self._m4b_is_building(job.id):
                wanted.add(QueueTask.M4B)
        lost = {task for task in wanted if (task, job.id) not in live}
        # The M4B build has its own lock and checks it itself.
        if lost - {QueueTask.M4B} and self._is_job_locked(job.id):
            lost &= {QueueTask.M4B}
        return lost

    async def _requeue_lost(self, job: Job, tasks: Set[QueueTask]) -> None:
        if QueueTask.CHAPTERS in tasks:
            await self.enqueue_chapters(job.id)
        if QueueTask.M4B in tasks:
            await self._queue.enqueue_m4b(job.id)
        if QueueTask.PROCESS not in tasks:
            return
        if job.continue_requested:
            await self.continue_if_requested(job.id)
        else:
            await self._recover(job, count=job.status is not JobStatus.QUEUED)

    async def delete_expired(self, ttl_seconds: float) -> list[str]:
        """Delete finished and failed jobs that nothing changed for ``ttl_seconds``."""
        cutoff = time.time() - ttl_seconds
        deleted: list[str] = []
        for job_id in await self._filesystem().list_job_ids():
            if self._last_change(job_id) >= cutoff:
                continue
            with self._exclusive_job_lock(job_id) as held:
                if not held:
                    continue
                try:
                    job = await self._filesystem().get_job(job_id)
                except DomainError:
                    continue
                if job is None or not is_terminal(job.status):
                    continue
                if self.waiting_chapters(job_id) or self._m4b_is_building(job_id):
                    continue
                await self._jobs.delete(job_id)
            deleted.append(job_id)
            logger.info("job_expired", extra={"job_id": job_id, "chunk_id": None})
        return deleted

    def _last_change(self, job_id: str) -> float:
        directory = self._job_directory(job_id)
        newest = 0.0
        # Chapter retries and exports leave status.json alone.
        for name in ("status.json", "chapters.json", "exports/m4b.json"):
            with suppress(OSError):
                newest = max(newest, (directory / name).stat().st_mtime)
        return newest

    async def recover_killed(self, job_id: str) -> None:
        """Run a job again after the process that ran it was killed.

        Every kill counts, also one before the first status change: a job that is
        too big for the memory would otherwise be tried for ever.
        """
        job = await self._filesystem().get_job(job_id)
        if job is not None and not is_terminal(job.status):
            await self._recover(job, count=True, keep_running=True)

    async def _recover(self, job: Job, *, count: bool, keep_running: bool = False) -> bool:
        if count and job.recovery_attempts >= self._max_recovery_attempts:
            await self.mark_failed(
                job.id,
                ErrorType.WORKER_FAILED,
                "job exceeded max crash recovery attempts",
            )
            return False
        # This is a new execution. Drop the previous timeout token and reuse this
        # run_count so we do not enqueue process-…-r0 again.
        updated = replace(
            job,
            recovery_attempts=job.recovery_attempts + (1 if count else 0),
            handled_rq_id=None,
        )
        await self._jobs.save(updated)
        await self._enqueue_or_restore(updated, job, keep_running=keep_running)
        logger.info(
            "job_recovered",
            extra={
                "job_id": job.id,
                "chunk_id": None,
                "recovery_attempts": updated.recovery_attempts,
                "status": job.status.value,
            },
        )
        return True

    async def _enqueue_or_restore(
        self, job: Job, previous: Job, *, keep_running: bool = False
    ) -> None:
        """Queue the saved ``job``. If that fails, bring back ``previous`` and raise.

        Otherwise the job would wait for a run that nobody will start.
        """
        try:
            await self._queue.enqueue(job.id, run_count=job.run_count, keep_running=keep_running)
        except Exception:
            # The task may have arrived although the answer did not. A worker that
            # already changed the job owns it now.
            if await self._filesystem().get_job(job.id) == job:
                await self._jobs.save(previous)
            logger.warning(
                "job_enqueue_rolled_back",
                extra={"job_id": job.id, "chunk_id": None, "status": previous.status.value},
            )
            raise

    def output_audio_path(self, job: Job) -> Path:
        return self._job_directory(job.id) / f"output.{job.output_format.value}"

    def output_subtitles_path(self, job: Job) -> Path:
        return self._job_directory(job.id) / "output.srt"

    def output_document_path(self, job: Job) -> Path:
        if job.document_format is None:
            raise DomainError(ErrorType.INVALID_INPUT, "document_format is required")
        directory = self._job_directory(job.id)
        path = (directory / f"output.{job.document_format.value}").resolve()
        if not path.is_relative_to(directory):
            raise DomainError(ErrorType.INVALID_INPUT, "invalid document path")
        return path

    def document_download_name(self, job: Job) -> str:
        stem = sanitize_source_name(job.source_name) or "translation"
        language = re.sub(r"[^\w.-]+", "_", job.target_language).strip("._") or "translation"
        fmt = job.document_format.value if job.document_format is not None else "txt"
        return f"{stem}.{language}.{fmt}"

    def load_chapter_manifest(self, job_id: str) -> ChapterManifest | None:
        factory = self._chapter_manifest_factory
        if factory is None:
            return None
        directory = self._job_directory(job_id)
        if not directory.is_dir():
            return None
        return factory(directory).load()

    def chapter_audio_path(self, job: Job, ordinal: int) -> Path:
        directory = self._job_directory(job.id)
        path = (directory / chapter_disk_name(ordinal, job.output_format.value)).resolve()
        if not path.is_relative_to(directory):
            raise DomainError(ErrorType.INVALID_INPUT, "invalid chapter path")
        return path

    def download_name(self, job: Job, suffix: str) -> str:
        return f"{book_title(job)}{suffix}"

    def chapter_download_name(self, job: Job, ordinal: int, title: str, total: int) -> str:
        return display_filename(ordinal, title, job.output_format.value, total=total)

    def _job_directory(self, job_id: str) -> Path:
        jobs_root = (self._storage_path / "jobs").resolve()
        directory = (jobs_root / job_id).resolve()
        if not directory.is_relative_to(jobs_root):
            raise DomainError(ErrorType.INVALID_INPUT, "invalid job_id")
        return directory

    def _filesystem(self) -> DiskJobStore:
        return self._disk_jobs

    async def _cleanup(self, job_id: str) -> None:
        with suppress(Exception):
            await self._source_storage.delete_job(job_id)
        with suppress(Exception):
            await self._jobs.delete(job_id)

    def _is_job_locked(self, job_id: str) -> bool:
        if fcntl is None:
            return False
        jobs_root = (self._storage_path / "jobs").resolve()
        lock_path = (jobs_root / job_id / ".lock").resolve()
        if not lock_path.is_relative_to(jobs_root):
            return False
        if not lock_path.is_file():
            return False
        try:
            with lock_path.open("r", encoding="utf-8") as lock_file:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                    return False
                except OSError:
                    return True
        except OSError:
            return False


class _JobStoreDiskAdapter:
    def __init__(self, jobs: JobStore) -> None:
        self._jobs = jobs

    async def save_job(self, job: Job) -> None:
        await self._jobs.save(job)

    async def get_job(self, job_id: str) -> Job | None:
        return await self._jobs.get(job_id)

    async def list_job_ids(self) -> list[str]:
        return list(await self._jobs.list_ids())


def _read_story(command: CreateJobCommand) -> tuple[str, DocumentFormat | None]:
    """Validate the text. The format is only looked up in subtitle mode, which needs it."""
    subtitle = command.mode is JobMode.SUBTITLE
    text = command.text.strip()
    if not text:
        raise DomainError(ErrorType.INVALID_INPUT, "text is required")
    if not subtitle:
        _reject_ass_outside_subtitle_mode(text, command.source_filename)
    if is_srt_document(text):
        _reject_unreadable_timecode(text)
    return text, detect_document_format(text) if subtitle else None


def _fresh_run(job: Job, **changes: Any) -> Job:
    """The job, queued again with the counters and the failure of its last run cleared."""
    return replace(
        job,
        status=JobStatus.QUEUED,
        error_type=None,
        message=None,
        error_stage=None,
        chunk_current=0,
        chunk_total=0,
        recovery_attempts=0,
        run_count=0,
        stalled_runs=0,
        continue_requested=False,
        progress_marker=0,
        run_baseline_marker=0,
        handled_rq_id=None,
        **changes,
    )


def _effective_engine(job: Job, default_engine: str) -> str:
    return (job.tts_engine or default_engine or "").strip().lower()


def _edge_continue_already_queued(job: Job) -> bool:
    return (
        job.tts_engine == EDGE_ENGINE
        and bool(job.edge_fallback_note)
        and not is_terminal(job.status)
    )


def _edge_continue_eligible(job: Job, *, default_engine: str) -> bool:
    """Only a failed voice-engine job. A yielded run still has its own RQ continuation."""
    if job.status is not JobStatus.FAILED:
        return False
    if _effective_engine(job, default_engine) == EDGE_ENGINE:
        return False
    return is_tts_engine_failure(job)


_UNSAFE_NAME = re.compile(r"[^\w.-]+")


def sanitize_source_name(filename: str | None) -> str | None:
    """Basename stem safe for storage and Content-Disposition."""
    if filename is None:
        return None
    base = filename.replace("\\", "/").split("/")[-1]
    stem = Path(base).stem
    cleaned = _UNSAFE_NAME.sub("_", stem)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._")[:80]
    return cleaned or None


def _reject_unreadable_timecode(text: str) -> None:
    broken = find_unreadable_timecode(text)
    if broken is not None:
        number, line = broken
        raise DomainError(
            ErrorType.INVALID_INPUT,
            f"line {number} of the subtitle has a timecode that cannot be read: {line[:60]}",
        )


def _reject_ass_outside_subtitle_mode(text: str, filename: str | None) -> None:
    """Audio modes would voice raw ``Dialogue:`` markup, so ASS stays translate-only."""
    is_ass_name = filename is not None and filename.strip().lower().endswith(".ass")
    if is_ass_name or detect_document_format(text) is DocumentFormat.ASS:
        raise DomainError(
            ErrorType.INVALID_INPUT, "ASS subtitles are only supported in subtitle mode"
        )


def _parse_document_format(value: str | None) -> DocumentFormat:
    if value is None or not value.strip():
        return DocumentFormat.TXT
    try:
        return DocumentFormat(value.strip().lower().lstrip("."))
    except ValueError:
        raise DomainError(
            ErrorType.INVALID_INPUT, "document_format must be txt, srt, vtt or ass"
        ) from None


def _parse_output_format(value: str) -> OutputFormat:
    try:
        return OutputFormat(value.strip().lower())
    except ValueError:
        raise DomainError(ErrorType.INVALID_INPUT, "output_format must be mp3 or wav") from None
