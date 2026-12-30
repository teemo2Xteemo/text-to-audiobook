from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from shutil import copyfile, rmtree

from app.application.capabilities import refresh_engine_voices
from app.application.pipeline.artifact_cache import PipelineArtifactCache
from app.application.pipeline.chapter_assembly import (
    assemble_ready_chapters,
    invalidate_chapters_for_chunks,
)
from app.application.pipeline.chapter_retry import (
    ChapterRun,
    drop_chunks,
    failed_chapters_summary,
    record_chapter_error,
)
from app.application.pipeline.chapters import (
    build_chapter_manifest,
    plan_chapter_chunks,
    split_chapters,
)
from app.application.pipeline.checkpoint import (
    STAGE_CHAPTER,
    STAGE_NARRATED,
    STAGE_NORMALIZED,
    STAGE_TRANSLATED,
    STAGE_TTS,
    CheckpointStore,
)
from app.application.pipeline.chunk import chunk_source
from app.application.pipeline.merge import merge_artifacts
from app.application.pipeline.merge_srt import merge_srt_cues
from app.application.pipeline.narrate import narrate_chunk
from app.application.pipeline.narrate_plan import (
    load_narrate_plan,
    plan_narration_chunks,
    prepared_narration_text,
    save_narrate_plan,
)
from app.application.pipeline.normalize import normalize_chunk
from app.application.pipeline.parse import is_srt_document, parse_source
from app.application.pipeline.parse_srt import parse_srt_cues, serialize_srt_cues
from app.application.pipeline.prune import prune_chunk_audio
from app.application.pipeline.retry import with_chunk_retry
from app.application.pipeline.speech_normalization import normalization_problem
from app.application.pipeline.subtitle_batch import (
    TextLine,
    estimate_duration_ms,
    join_batch,
    pack_batches,
    plan_text_units,
    render_text_layout,
    split_batch,
)
from app.application.pipeline.subtitle_formats import (
    detect_document_format,
    parse_document,
    render_document,
    write_timed_document,
)
from app.application.pipeline.subtitle_sentences import (
    assign_cue_texts,
    group_sentences,
    split_long_line,
)
from app.application.pipeline.timeline import ScheduledItem, schedule_srt_timeline
from app.application.pipeline.translate import translate_chunk
from app.application.pipeline.tts import select_voice, synthesize_chunk
from app.domain.audio import TTSSettings
from app.domain.chapters import (
    ChapterManifest,
    ChapterRecord,
    ChapterRequest,
    ChapterStatus,
    chapter_checkpoint_id,
    chapter_disk_name,
)
from app.domain.chunking import CHUNK_MAX_CHARS, Chunk
from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import (
    Job,
    JobMode,
    JobStatus,
    OutputFormat,
    SrtTiming,
    assert_legal_transition,
    is_at_or_past,
    is_terminal,
)
from app.domain.languages import AUTO_SOURCE_LANGUAGE, resolve_source_language
from app.domain.ports import (
    AudioProcessor,
    ChapterManifestStore,
    CheckpointStorage,
    JobStore,
    LanguageDetector,
    NarrationProcessor,
    TextNormalizer,
    TranslationProvider,
    TTSProvider,
)
from app.domain.retry import RetryPolicy
from app.domain.srt import SRTCue, TimedChunk
from app.domain.subtitles import SUBTITLE_FORMATS, DocumentFormat, SubtitleDocument

logger = logging.getLogger(__name__)


def _legacy_chunk_progress(workspace: Path, checkpoints: CheckpointStore) -> bool:
    """In-flight work from before chapter manifests. Do not re-cut it."""
    if checkpoints.entry_count() > 0:
        return True
    chunks_dir = workspace / "chunks"
    if not chunks_dir.is_dir():
        return False
    return any(chunks_dir.glob("chunk-*.translated.txt"))


def _forget_chunks_whose_text_changed(
    workspace: Path,
    checkpoints: CheckpointStore,
    chunks: list[Chunk],
) -> list[int]:
    """A checkpoint is for one text. A new split must not reuse its audio.

    Returns chunk indexes whose checkpoints were dropped. Their chapter files
    are stale and must be invalidated by the caller.
    """
    forgotten: list[int] = []
    for chunk in chunks:
        path = workspace / "chunks" / f"{chunk.id}.translated.txt"
        if not path.is_file():
            continue
        try:
            saved = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if saved != chunk.text:
            checkpoints.forget_chunk(chunk.id)
            forgotten.append(chunk.index)
    return forgotten


# These hit every chapter, so failing them one by one would only waste calls.
_BOOK_WIDE_ERRORS = frozenset(
    {
        ErrorType.PROVIDER_CONFIGURATION_ERROR,
        ErrorType.STORAGE_FAILED,
        ErrorType.UNSUPPORTED_LANGUAGE,
    }
)
# This many chapters failing with no finished chunk in between means an outage.
_MAX_CHAPTER_FAILURES_IN_A_ROW = 3


class _ChaptersFailed(DomainError):
    """The run finished every chapter it could, and some of them failed."""

    def __init__(self, error_type: ErrorType, message: str, *, stage: str | None) -> None:
        super().__init__(error_type, message)
        self.stage = stage


class _BudgetYield(Exception):
    """Stop scheduling new work so the worker can enqueue another run."""

    def __init__(self, job: Job) -> None:
        self.job = job
        super().__init__(job.id)


class _BatchPaused(Exception):
    """A batch stopped between per-line calls at the run budget.

    Raised inside one chunk only. The chunk queue turns it into a ``_BudgetYield``
    with the current job once every in-flight call has finished, so no sibling
    batch is cancelled and its paid output is checkpointed.
    """


class PipelineOrchestrator:
    def __init__(
        self,
        *,
        translation: TranslationProvider,
        tts: TTSProvider,
        narration: NarrationProcessor,
        detector: LanguageDetector,
        audio: AudioProcessor,
        jobs: JobStore,
        checkpoint_storage_factory: Callable[[Path], CheckpointStorage],
        chapter_manifest_factory: Callable[[Path], ChapterManifestStore] | None = None,
        artifact_cache: PipelineArtifactCache | None = None,
        max_chars: int = CHUNK_MAX_CHARS,
        retry_policy: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        translation_concurrency: int = 1,
        tts_concurrency: int = 1,
        chapter_pause_ms: int = 0,
        text_normalizer: TextNormalizer | None = None,
        max_stalled_runs: int = 3,
        max_job_runs: int = 500,
        continue_past_failed_chapters: bool = False,
        prune_chunk_audio: bool = False,
        stop_requested: Callable[[], bool] | None = None,
    ) -> None:
        self._translation = translation
        self._tts = tts
        self._narration = narration
        self._detector = detector
        self._audio = audio
        self._jobs = jobs
        self._artifact_cache = artifact_cache
        self._checkpoint_storage_factory = checkpoint_storage_factory
        self._chapter_manifest_factory = chapter_manifest_factory
        self._chapter_lock = asyncio.Lock()
        self._manifest_bound = False
        self._manifest: ChapterManifest | None = None
        self._manifest_store: ChapterManifestStore | None = None
        self._max_chars = max_chars
        # TODO: require retry_policy (no constructor fallback). These literals
        # duplicate Settings / factory defaults; Settings should be the only source.
        self._retry_policy = retry_policy or RetryPolicy(max_attempts=3, backoff_seconds=1.0)
        self._sleep = sleep or asyncio.sleep
        self._translation_concurrency = max(1, translation_concurrency)
        self._tts_concurrency = max(1, tts_concurrency)
        self._chapter_pause_ms = max(0, chapter_pause_ms)
        self._text_normalizer = text_normalizer
        self._active_chunk_id: str | None = None
        self._max_stalled_runs = max(1, max_stalled_runs)
        self._max_job_runs = max(1, max_job_runs)
        self._prune_chunk_audio = prune_chunk_audio
        # True once the worker is shutting down. The run then ends like at its budget.
        self._stop_requested = stop_requested or (lambda: False)
        self._deadline: float | None = None
        self._budget_window: float | None = None
        self._run_baseline = 0
        self._checkpoints: CheckpointStore | None = None
        self._continue_past_failed_chapters = continue_past_failed_chapters
        self._chapter_failure_streak = 0
        # Set while one chapter is retried: no other chapter is touched, and these
        # chunks are read again instead of being filled from the shared cache.
        self._single_chapter = False
        self._uncached_chunk_ids: frozenset[str] = frozenset()

    async def run(
        self,
        job: Job,
        text: str,
        *,
        workspace: Path,
        deadline: float | None = None,
    ) -> Job:
        if is_terminal(job.status):
            return job
        if job.mode == JobMode.UNKNOWN:
            return await self._fail(job, ErrorType.INVALID_INPUT, "Unknown job mode")
        workspace.mkdir(parents=True, exist_ok=True)
        self._manifest_bound = False
        self._manifest = None
        self._manifest_store = None
        checkpoints = CheckpointStore(storage=self._checkpoint_storage_factory(workspace))
        self._checkpoints = checkpoints
        self._chapter_failure_streak = 0
        self._deadline = deadline
        started = time.monotonic()
        self._budget_window = None if deadline is None else max(0.0, deadline - started)
        if job.status is not JobStatus.QUEUED:
            logger.info(
                "pipeline_resumed",
                extra={"job_id": job.id, "chunk_id": None, "stage": job.status.value},
            )
        try:
            checkpoints.compact()
            self._run_baseline = checkpoints.entry_count()
            if job.run_baseline_marker != self._run_baseline:
                job = replace(job, run_baseline_marker=self._run_baseline)
                await self._jobs.save(job)
            if job.status is JobStatus.QUEUED:
                # A new or retried job. A continued run keeps its later status, so a
                # chapter that already spent its retries is not tried on every run.
                self._reopen_unfinished_chapters(workspace)
            job = await self._advance(job, JobStatus.PARSING)
            if job.mode is JobMode.SUBTITLE:
                result = await self._run_subtitle(
                    job, text, workspace=workspace, checkpoints=checkpoints
                )
            elif job.mode == JobMode.NARRATE and not (
                job.srt_timing is SrtTiming.ALIGNED and is_srt_document(text)
            ):
                result = await self._run_narrate(
                    job, text, workspace=workspace, checkpoints=checkpoints
                )
            elif is_srt_document(text):
                result = await self._run_srt(
                    job, text, workspace=workspace, checkpoints=checkpoints
                )
            else:
                result = await self._run_plain(
                    job, text, workspace=workspace, checkpoints=checkpoints
                )
        except _BudgetYield as yielded:
            return await self._yield(yielded.job, checkpoints)
        except _ChaptersFailed as exc:
            return await self._fail(job, exc.error_type, exc.message, stage=exc.stage)
        except DomainError as exc:
            return await self._fail(job, exc.error_type, exc.message)
        except OSError:
            return await self._fail(job, ErrorType.STORAGE_FAILED, "failed to write artifacts")
        done = await self._commit_progress(result, checkpoints)
        await self._prune_finished(done, workspace)
        return done

    async def _prune_finished(self, job: Job, workspace: Path) -> None:
        if not self._prune_chunk_audio:
            return
        factory = self._chapter_manifest_factory
        await prune_chunk_audio(
            job,
            workspace,
            audio=self._audio,
            manifest_store=None if factory is None else factory(workspace),
        )

    async def run_chapter(
        self,
        job: Job,
        request: ChapterRequest,
        *,
        workspace: Path,
        deadline: float | None = None,
        on_started: Callable[[], None] | None = None,
    ) -> ChapterRun:
        """Retry or regenerate one chapter of a finished job.

        The job status does not change. A completed book is merged again, and the
        old chapter file stays in place until the new one is complete.
        """
        checkpoints = CheckpointStore(storage=self._checkpoint_storage_factory(workspace))
        self._checkpoints = checkpoints
        self._forget_chapter_state()
        self._deadline = deadline
        self._active_chunk_id = None
        manifest, store = self._chapter_state(workspace)
        record = None if manifest is None else manifest.by_ordinal(request.ordinal)
        if manifest is None or store is None or record is None:
            return ChapterRun.FAILED
        only_merge = record.merge_failed and not request.force
        if record.status is ChapterStatus.READY and not request.force and not only_merge:
            return ChapterRun.READY
        stage = JobStatus.MERGING if only_merge else JobStatus.TRANSLATING
        self._single_chapter = True
        try:
            chunks = load_narrate_plan(workspace)
            if not chunks:
                raise DomainError(ErrorType.STORAGE_FAILED, "the saved chunk plan is missing")
            owned = [
                chunk for chunk in chunks if record.chunk_first <= chunk.index <= record.chunk_last
            ]
            if only_merge:
                await self._merge_replaced(job, chunks, workspace, checkpoints, manifest, store)
                return ChapterRun.READY
            if request.force:
                self._uncached_chunk_ids = frozenset(chunk.id for chunk in owned)
                if not request.started:
                    drop_chunks(checkpoints, owned, workspace, text=request.retranslate)
            if on_started is not None:
                on_started()
            self._run_baseline = checkpoints.entry_count()
            if job.mode is JobMode.NARRATE or job.source_language == job.target_language:
                job = await self._pass_through_chunks(
                    job,
                    owned,
                    workspace,
                    checkpoints,
                    stage=STAGE_TRANSLATED,
                    active_status=JobStatus.TRANSLATING,
                    suffix=".translated.txt",
                )
            else:
                job = await self._translate_chunks(job, owned, workspace, checkpoints)
            stage = JobStatus.PREPARING_TTS
            job = await self._narrate_chunks(job, owned, workspace, checkpoints)
            stage = JobStatus.GENERATING_AUDIO
            job = await self._generate_audio(job, owned, workspace, checkpoints)
            await self._replace_chapter(
                job, record, owned, manifest, store, workspace, checkpoints, force=request.force
            )
            stage = JobStatus.MERGING
            await self._merge_replaced(job, chunks, workspace, checkpoints, manifest, store)
            return ChapterRun.READY
        except _BudgetYield:
            if self._stop_requested() or checkpoints.entry_count() > self._run_baseline:
                return ChapterRun.YIELDED
            error = DomainError(ErrorType.TIMEOUT, "no progress in one run")
        except DomainError as exc:
            error = exc
        except OSError:
            error = DomainError(ErrorType.STORAGE_FAILED, "failed to write artifacts")
        finally:
            self._single_chapter = False
            self._uncached_chunk_ids = frozenset()
        if (
            request.force
            and record.status is ChapterStatus.READY
            and stage is not JobStatus.MERGING
        ):
            # Half of a new reading must not reach the book.
            drop_chunks(checkpoints, owned, workspace, text=False)
        record_chapter_error(
            store, record.ordinal, error.error_type, error.message, stage=stage.value
        )
        logger.warning(
            "pipeline_chapter_failed",
            extra={
                "job_id": job.id,
                "chunk_id": chapter_checkpoint_id(record.ordinal),
                "error_type": error.error_type.value,
                "stage": stage.value,
            },
        )
        return ChapterRun.FAILED

    async def _merge_replaced(
        self,
        job: Job,
        chunks: list[Chunk],
        workspace: Path,
        checkpoints: CheckpointStore,
        manifest: ChapterManifest,
        store: ChapterManifestStore,
    ) -> None:
        """Merge a completed book again. The merge takes in every replaced chapter."""
        if job.status is not JobStatus.COMPLETED:
            return
        await self._merge(job, chunks, workspace, checkpoints)
        outdated = [item for item in manifest.chapters if item.merge_failed]
        for item in outdated:
            item.clear_error()
        if outdated:
            store.save(manifest)
        await self._prune_finished(job, workspace)

    async def _replace_chapter(
        self,
        job: Job,
        record: ChapterRecord,
        owned: list[Chunk],
        manifest: ChapterManifest,
        store: ChapterManifestStore,
        workspace: Path,
        checkpoints: CheckpointStore,
        *,
        force: bool,
    ) -> None:
        """Assemble the new file over the old one. On failure the old one stays ready."""
        key = chapter_checkpoint_id(record.ordinal)
        previous = replace(record) if record.status is ChapterStatus.READY else None
        checkpoints.drop(chunk_ids={key})
        if force and previous is not None:
            record.generation += 1
        try:
            await assemble_ready_chapters(
                audio=self._audio,
                job=job,
                chunks=owned,
                workspace=workspace,
                checkpoints=checkpoints,
                manifest=manifest,
                store=store,
                only_chunk_index=record.chunk_first,
            )
        except BaseException:
            if previous is not None:
                vars(record).update(vars(previous))
                checkpoints.record(
                    key,
                    STAGE_CHAPTER,
                    workspace / chapter_disk_name(record.ordinal, job.output_format.value),
                )
                store.save(manifest)
            raise

    async def _run_plain(
        self,
        job: Job,
        text: str,
        *,
        workspace: Path,
        checkpoints: CheckpointStore,
    ) -> Job:
        normalized, resolved = await parse_source(text, job.source_language, self._detector)
        chunks = self._chunks_for(
            normalized,
            workspace,
            checkpoints,
            forget_on_plan=False,
            legacy_if_in_flight=True,
        )
        job = replace(
            job,
            source_language=resolved,
            chunk_current=0 if job.status is JobStatus.PARSING else job.chunk_current,
            chunk_total=len(chunks),
        )
        await self._jobs.save(job)

        job = await self._advance(job, JobStatus.TRANSLATING)
        if job.source_language == job.target_language:
            job = await self._pass_through_chunks(
                job,
                chunks,
                workspace,
                checkpoints,
                stage=STAGE_TRANSLATED,
                active_status=JobStatus.TRANSLATING,
                suffix=".translated.txt",
            )
        else:
            job = await self._translate_chunks(job, chunks, workspace, checkpoints)

        return await self._finish_audio(job, chunks, workspace, checkpoints)

    async def _run_narrate(
        self,
        job: Job,
        text: str,
        *,
        workspace: Path,
        checkpoints: CheckpointStore,
    ) -> Job:
        _, resolved = await parse_source(text, job.source_language, self._detector)
        chunks = self._chunks_for(
            text,
            workspace,
            checkpoints,
            forget_on_plan=True,
            legacy_if_in_flight=False,
            narration=True,
        )
        if not chunks:
            raise DomainError(ErrorType.INVALID_INPUT, "No readable text found for narration")
        target_lang = (
            resolved
            if not job.target_language or job.target_language == AUTO_SOURCE_LANGUAGE
            else job.target_language
        )
        job = replace(
            job,
            source_language=resolved,
            target_language=target_lang,
            chunk_current=0 if job.status is JobStatus.PARSING else job.chunk_current,
            chunk_total=len(chunks),
        )
        await self._jobs.save(job)

        job = await self._advance(job, JobStatus.TRANSLATING)
        job = await self._pass_through_chunks(
            job,
            chunks,
            workspace,
            checkpoints,
            stage=STAGE_TRANSLATED,
            active_status=JobStatus.TRANSLATING,
            suffix=".translated.txt",
        )

        return await self._finish_audio(job, chunks, workspace, checkpoints)

    async def _finish_audio(
        self,
        job: Job,
        chunks: list[Chunk],
        workspace: Path,
        checkpoints: CheckpointStore,
    ) -> Job:
        job = await self._advance(job, JobStatus.PREPARING_TTS)
        job = await self._narrate_chunks(job, chunks, workspace, checkpoints)

        job = await self._advance(job, JobStatus.GENERATING_AUDIO)
        job = await self._generate_audio(job, chunks, workspace, checkpoints)
        self._raise_for_failed_chapters(workspace)

        job = await self._begin_merge(job, len(chunks))
        job = await self._merge(job, chunks, workspace, checkpoints)

        return await self._advance(job, JobStatus.COMPLETED)

    async def _run_srt(
        self,
        job: Job,
        text: str,
        *,
        workspace: Path,
        checkpoints: CheckpointStore,
    ) -> Job:
        cues = parse_srt_cues(text)
        try:
            timed_chunks = merge_srt_cues(cues, max_chars=self._max_chars)
        except ValueError as exc:
            raise DomainError(ErrorType.INVALID_INPUT, f"invalid subtitle cues: {exc}") from exc
        if not timed_chunks:
            raise DomainError(ErrorType.INVALID_INPUT, "text is required")

        sample_text = " ".join(c.text for c in cues if c.text).strip()
        if not sample_text:
            raise DomainError(ErrorType.INVALID_INPUT, "text is required")

        resolved = await resolve_source_language(sample_text, job.source_language, self._detector)
        chunks = [
            Chunk(
                id=f"chunk-{tc.chunk_index + 1:03d}",
                text=tc.text,
                index=tc.chunk_index + 1,
            )
            for tc in timed_chunks
        ]
        job = replace(
            job,
            source_language=resolved,
            chunk_current=0 if job.status is JobStatus.PARSING else job.chunk_current,
            chunk_total=len(chunks),
        )
        await self._jobs.save(job)

        job = await self._advance(job, JobStatus.TRANSLATING)
        # Narrate never translates, even if source/target tags drift apart after resolution.
        if job.mode is not JobMode.NARRATE and job.source_language != job.target_language:
            job = await self._translate_chunks(job, chunks, workspace, checkpoints)
        else:
            job = await self._pass_through_chunks(
                job,
                chunks,
                workspace,
                checkpoints,
                stage=STAGE_TRANSLATED,
                active_status=JobStatus.TRANSLATING,
                suffix=".translated.txt",
            )

        job = await self._advance(job, JobStatus.PREPARING_TTS)
        job = await self._narrate_chunks(job, chunks, workspace, checkpoints)

        job = await self._advance(job, JobStatus.GENERATING_AUDIO)
        job = await self._generate_audio(job, chunks, workspace, checkpoints)

        job = await self._begin_merge(job, len(chunks))
        job = await self._merge_srt(job, timed_chunks, chunks, workspace)

        return await self._advance(job, JobStatus.COMPLETED)

    async def _run_subtitle(
        self,
        job: Job,
        text: str,
        *,
        workspace: Path,
        checkpoints: CheckpointStore,
    ) -> Job:
        """Translate subtitles or text and write ``output.<fmt>``. No TTS."""
        detected = detect_document_format(text)
        doc = parse_document(text) if detected in SUBTITLE_FORMATS else None
        if doc is not None and job.document_format is not doc.format:
            job = replace(job, document_format=doc.format)
        groups: list[list[int]] = []
        layout: list[TextLine] | None = None
        if doc is not None:
            groups = group_sentences(doc.cues)
            units = [" ".join(doc.cues[index].text for index in group) for group in groups]
            line_total = sum(1 for cue in doc.cues if cue.translatable)
        else:
            units, layout = plan_text_units(text, self._max_chars)
            line_total = len(units)
            if not units:
                raise DomainError(ErrorType.INVALID_INPUT, "text is required")

        sample = " ".join(units) if units else text[:8192]
        resolved = await resolve_source_language(sample, job.source_language, self._detector)
        chunks, batches = self._subtitle_plan(units, workspace, checkpoints)
        job = replace(
            job,
            source_language=resolved,
            chunk_current=0 if job.status is JobStatus.PARSING else job.chunk_current,
            chunk_total=len(chunks),
            line_total=line_total,
        )
        await self._jobs.save(job)
        job = await self._advance(job, JobStatus.TRANSLATING)
        same_language = job.source_language == job.target_language

        if doc is not None and (same_language or not groups):
            rendered = render_document(doc, [cue.raw for cue in doc.cues])
            if job.status is JobStatus.TRANSLATING:
                job = replace(job, chunk_current=job.chunk_total)
                await self._jobs.save(job)
        else:
            if same_language:
                translated_units = list(units)
                if job.status is JobStatus.TRANSLATING:
                    job = replace(job, chunk_current=job.chunk_total)
                    await self._jobs.save(job)
            else:
                job = await self._translate_chunks(
                    job, chunks, workspace, checkpoints, batched=True
                )
                broken = _unsplittable_chunks(chunks, batches, workspace)
                if broken:
                    # A checkpointed chunk that cannot be split (an older run, a
                    # bad file) is translated again once instead of failing forever.
                    _forget_subtitle_chunks(broken, workspace, checkpoints)
                    job = await self._translate_chunks(
                        job, chunks, workspace, checkpoints, batched=True
                    )
                translated_units = _read_translated_units(chunks, batches, workspace)
            rendered = _compose_subtitle_text(job, doc, groups, layout, translated_units)

        fmt = job.document_format
        if fmt is None:
            raise DomainError(ErrorType.INVALID_INPUT, "document_format is required")
        job = await self._advance(job, JobStatus.MERGING)
        output = workspace / f"output.{fmt.value}"
        output.write_bytes(rendered.encode("utf-8"))
        if not _nonempty(output):
            raise DomainError(ErrorType.STORAGE_FAILED, "failed to write translated document")
        logger.info(
            "pipeline_merged",
            extra={"job_id": job.id, "chunk_id": None, "stage": "merging"},
        )
        return await self._advance(job, JobStatus.COMPLETED)

    def _subtitle_plan(
        self,
        units: list[str],
        workspace: Path,
        checkpoints: CheckpointStore,
    ) -> tuple[list[Chunk], list[list[int]]]:
        """Reuse the saved batch split so a resume maps ``chunk-NNN`` to the same lines.

        A chunk size change between runs (a budget yield, then a new deploy) must
        not put a finished chunk's translation onto different cues.
        """
        planned = load_narrate_plan(workspace)
        if planned is not None:
            batches = _batches_from_plan(planned, units)
            if batches is not None:
                return planned, batches
            # The saved split no longer matches these lines: none of its work applies.
            stale: set[str] = set()
            for chunk in planned:
                stale.add(chunk.id)
                stale.update(
                    _sentence_id(chunk.id, index) for index in range(len(chunk.text.split("\n")))
                )
            checkpoints.drop(chunk_ids=stale)
        batches = pack_batches(units, self._max_chars) if units else []
        chunks = [
            Chunk(
                id=f"chunk-{number:03d}",
                text=join_batch([units[index] for index in batch]),
                index=number,
            )
            for number, batch in enumerate(batches, start=1)
        ]
        if chunks:
            save_narrate_plan(workspace, chunks)
        return chunks, batches

    async def _pass_through_chunks(
        self,
        job: Job,
        chunks: list[Chunk],
        workspace: Path,
        checkpoints: CheckpointStore,
        *,
        stage: str,
        active_status: JobStatus,
        suffix: str,
    ) -> Job:
        job = await self._reset_chunk_progress(job, active_status)
        for chunk in chunks:
            self._active_chunk_id = chunk.id
            path = workspace / "chunks" / f"{chunk.id}{suffix}"
            if not checkpoints.is_complete(chunk.id, stage):
                if self._budget_exhausted():
                    raise _BudgetYield(job)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(chunk.text, encoding="utf-8")
                checkpoints.record(chunk.id, stage, path)
            job = await self._touch_chunk(job, chunk, stage, active_status=active_status)
        return job

    async def _merge_srt(
        self,
        job: Job,
        timed_chunks: list[TimedChunk],
        chunks: list[Chunk],
        workspace: Path,
    ) -> Job:
        ext = job.output_format.value
        translated_timed_chunks: list[TimedChunk] = []
        for i, tc in enumerate(timed_chunks):
            trans_path = workspace / "chunks" / f"{chunks[i].id}.translated.txt"
            if trans_path.is_file():
                chunk_text = trans_path.read_text(encoding="utf-8").strip()
            else:
                chunk_text = tc.text
            translated_timed_chunks.append(replace(tc, text=chunk_text))

        async def _speech_wav(chunk: Chunk) -> tuple[Path, int]:
            speech_norm_path = workspace / "audio" / f"{chunk.id}.normalized.{ext}"
            # Not ``{chunk.id}.wav``: in a WAV job that is the raw voice file.
            speech_wav = workspace / "audio" / f"{chunk.id}.speech.wav"
            if not _nonempty(speech_wav):
                await self._audio.normalize(
                    speech_norm_path,
                    speech_wav,
                    output_format=OutputFormat.WAV,
                    bitrate_kbps=job.output_bitrate_kbps,
                )
            return speech_wav, await self._audio.get_duration_ms(speech_wav)

        speech = await self._map_audio(job, chunks, _speech_wav)
        speech_wav_paths = [path for path, _ in speech]
        durations_ms = [duration for _, duration in speech]

        try:
            schedule = schedule_srt_timeline(translated_timed_chunks, durations_ms)
        except ValueError as exc:
            raise DomainError(
                ErrorType.AUDIO_PROCESSING_FAILED, f"timeline scheduling failed: {exc}"
            ) from exc

        silence_dir = workspace / "silence"
        silence_dir.mkdir(parents=True, exist_ok=True)
        speech_durations: dict[int, int] = {}

        async def _timeline_item(numbered: tuple[int, ScheduledItem]) -> Path:
            position, item = numbered
            if item.is_silence:
                silence_path = silence_dir / f"silence_{position}.wav"
                await self._audio.generate_silence(
                    item.duration_ms,
                    silence_path,
                    output_format=OutputFormat.WAV,
                    bitrate_kbps=job.output_bitrate_kbps,
                )
                return silence_path
            assert item.chunk_index is not None
            speech_wav = speech_wav_paths[item.chunk_index]
            if item.tempo_factor == 1.0:
                speech_durations[item.chunk_index] = item.duration_ms
                return speech_wav
            tempo_path = workspace / "audio" / f"{chunks[item.chunk_index].id}.tempo.wav"
            await self._audio.adjust_tempo(
                speech_wav,
                tempo_path,
                item.tempo_factor,
                output_format=OutputFormat.WAV,
                bitrate_kbps=job.output_bitrate_kbps,
            )
            speech_durations[item.chunk_index] = await self._audio.get_duration_ms(tempo_path)
            return tempo_path

        merge_sources = await self._map_audio(job, list(enumerate(schedule.items)), _timeline_item)

        if not merge_sources:
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "audio merge failed")

        timeline_wav = workspace / "timeline.wav"
        await merge_artifacts(
            self._audio,
            merge_sources,
            timeline_wav,
            output_format=OutputFormat.WAV,
            bitrate_kbps=job.output_bitrate_kbps,
        )
        if not _nonempty(timeline_wav):
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "audio merge failed")

        destination = workspace / f"output.{ext}"
        if job.output_format is OutputFormat.MP3:
            # Re-encodes the merged timeline. The processor scales this call
            # with duration, up to the worker job timeout. Chunk calls stay short.
            await self._audio.normalize(
                timeline_wav,
                destination,
                output_format=OutputFormat.MP3,
                bitrate_kbps=job.output_bitrate_kbps,
                full_encode=True,
            )
        else:
            if destination != timeline_wav:
                copyfile(timeline_wav, destination)

        if not _nonempty(destination):
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "audio merge failed")

        timeline_wav.unlink(missing_ok=True)
        rmtree(silence_dir, ignore_errors=True)

        speech_items = [item for item in schedule.items if not item.is_silence]
        output_cues = [
            SRTCue(
                index=idx,
                start_ms=item.scheduled_start_ms,
                end_ms=item.scheduled_start_ms
                + speech_durations.get(item.chunk_index, item.duration_ms),
                text=item.subtitle_text or "",
            )
            for idx, item in enumerate(speech_items, start=1)
        ]
        output_srt_path = workspace / "output.srt"
        output_srt_path.write_text(serialize_srt_cues(output_cues), encoding="utf-8")

        logger.info(
            "pipeline_merged",
            extra={
                "job_id": job.id,
                "chunk_id": None,
                "stage": "merging",
                "max_drift_ms": schedule.max_drift_ms,
                "final_drift_ms": schedule.final_drift_ms,
            },
        )
        return job

    async def _translate_chunks(
        self,
        job: Job,
        chunks: list[Chunk],
        workspace: Path,
        checkpoints: CheckpointStore,
        *,
        batched: bool = False,
    ) -> Job:
        job = await self._reset_chunk_progress(job, JobStatus.TRANSLATING)
        lock = asyncio.Lock()
        already_completed_ids = {
            c.id for c in chunks if checkpoints.is_complete(c.id, STAGE_TRANSLATED)
        }
        completed_count = len(already_completed_ids)
        if completed_count > 0 and job.status is JobStatus.TRANSLATING:
            job = replace(job, chunk_current=completed_count)
            await self._jobs.save(job)

        paused = False

        async def _process_chunk(chunk: Chunk) -> None:
            nonlocal job, completed_count, paused
            if self._in_failed_chapter(chunk, workspace):
                return
            try:
                path = workspace / "chunks" / f"{chunk.id}.translated.txt"
                uncached = chunk.id in self._uncached_chunk_ids
                if not checkpoints.is_complete(chunk.id, STAGE_TRANSLATED):
                    filled = False
                    if self._artifact_cache is not None and not uncached:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        filled = self._artifact_cache.fill_translation(
                            text=chunk.text,
                            source_language=job.source_language,
                            target_language=job.target_language,
                            destination=path,
                            job_id=job.id,
                            chunk_id=chunk.id,
                        )
                    if filled and batched and not _batch_fits(chunk.text, path):
                        # The cache is keyed on text only. Another mode may have
                        # stored a translation of this text with other line breaks.
                        filled = False
                    if filled:
                        async with lock:
                            checkpoints.record(chunk.id, STAGE_TRANSLATED, path)
                    else:

                        async def _translate() -> str:
                            if batched:
                                return await self._translate_batch(
                                    job, chunk, workspace, checkpoints, lock
                                )
                            return await translate_chunk(
                                chunk.text,
                                source_language=job.source_language,
                                target_language=job.target_language,
                                provider=self._translation,
                            )

                        try:
                            translated = await with_chunk_retry(
                                _translate,
                                policy=self._retry_policy,
                                sleep=self._sleep,
                                job_id=job.id,
                                chunk_id=chunk.id,
                                stage=STAGE_TRANSLATED,
                            )
                        except _BatchPaused:
                            # Finished lines are checkpointed; the chunk resumes next run.
                            paused = True
                            return
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(translated, encoding="utf-8")
                        async with lock:
                            checkpoints.record(chunk.id, STAGE_TRANSLATED, path)
                        if self._artifact_cache is not None:
                            self._artifact_cache.store_translation(
                                text=chunk.text,
                                source_language=job.source_language,
                                target_language=job.target_language,
                                source=path,
                                job_id=job.id,
                                chunk_id=chunk.id,
                            )

                async with lock:
                    completed_count += 1
                    already_completed_ids.add(chunk.id)
                    if job.status is JobStatus.TRANSLATING:
                        job = self._with_chunk_progress(job, chunk_current=completed_count)
                        await self._jobs.save(job)
                    logger.info(
                        "pipeline_chunk_done",
                        extra={
                            "job_id": job.id,
                            "chunk_id": chunk.id,
                            "stage": STAGE_TRANSLATED,
                        },
                    )
                self._chapter_failure_streak = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._contain_failure(exc, chunk, JobStatus.TRANSLATING, workspace):
                    return
                if self._active_chunk_id is None:
                    self._active_chunk_id = chunk.id
                raise

        queue: asyncio.Queue[Chunk] = asyncio.Queue()
        for chunk in chunks:
            if chunk.id not in already_completed_ids:
                queue.put_nowait(chunk)

        if queue.empty():
            return job

        self._active_chunk_id = None
        effective_concurrency = min(
            self._translation_concurrency,
            getattr(self._translation, "max_concurrency", self._translation_concurrency),
        )
        await self._drain_chunk_queue(
            queue,
            _process_chunk,
            worker_count=min(effective_concurrency, queue.qsize()),
        )
        if paused or (self._budget_exhausted() and not queue.empty()):
            raise _BudgetYield(job)
        return job

    async def _translate_batch(
        self,
        job: Job,
        chunk: Chunk,
        workspace: Path,
        checkpoints: CheckpointStore,
        lock: asyncio.Lock,
    ) -> str:
        """Translate one newline-separated batch. Fall back per line on a bad count.

        Each fallback line is checkpointed, so a resume does not repeat it and a
        line cannot drift onto another line's cues.
        """
        source_lines = [line.strip() for line in chunk.text.split("\n") if line.strip()]
        if not source_lines:
            return ""
        sentences: list[str | None] = [None] * len(source_lines)
        for index in range(len(source_lines)):
            sentence_id = _sentence_id(chunk.id, index)
            path = workspace / "chunks" / f"{sentence_id}.translated.txt"
            if checkpoints.is_complete(sentence_id, STAGE_TRANSLATED):
                sentences[index] = _one_line(path.read_text(encoding="utf-8"), source_lines[index])
        missing = [index for index, value in enumerate(sentences) if value is None]
        if not missing:
            return join_batch([value or "" for value in sentences])

        if len(missing) == len(source_lines):
            translated = await translate_chunk(
                chunk.text,
                source_language=job.source_language,
                target_language=job.target_language,
                provider=self._translation,
            )
            if len(source_lines) == 1:
                # One unit cannot drift onto another: keep the answer on one line
                # instead of paying for the same text again.
                return _one_line(translated, source_lines[0])
            parts = split_batch(translated, len(source_lines))
            if parts is not None:
                return join_batch(parts)

        for index in missing:
            if self._budget_exhausted() and any(value is not None for value in sentences):
                raise _BatchPaused(chunk.id)
            line = source_lines[index]
            sentence_id = _sentence_id(chunk.id, index)
            path = workspace / "chunks" / f"{sentence_id}.translated.txt"
            filled = False
            if self._artifact_cache is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                filled = self._artifact_cache.fill_translation(
                    text=line,
                    source_language=job.source_language,
                    target_language=job.target_language,
                    destination=path,
                    job_id=job.id,
                    chunk_id=sentence_id,
                )
            if not filled:
                translated = await translate_chunk(
                    line,
                    source_language=job.source_language,
                    target_language=job.target_language,
                    provider=self._translation,
                )
                path.parent.mkdir(parents=True, exist_ok=True)
                # One source line must stay one line, or the batch split drifts.
                path.write_text(_one_line(translated, line), encoding="utf-8")
                if self._artifact_cache is not None:
                    self._artifact_cache.store_translation(
                        text=line,
                        source_language=job.source_language,
                        target_language=job.target_language,
                        source=path,
                        job_id=job.id,
                        chunk_id=sentence_id,
                    )
            # A cache hit can hold line breaks from another mode's translation.
            stored = _one_line(path.read_text(encoding="utf-8"), line)
            async with lock:
                checkpoints.record(sentence_id, STAGE_TRANSLATED, path)
            sentences[index] = stored
        return join_batch([value or "" for value in sentences])

    async def _narrate_chunks(
        self,
        job: Job,
        chunks: list[Chunk],
        workspace: Path,
        checkpoints: CheckpointStore,
    ) -> Job:
        job = await self._reset_chunk_progress(job, JobStatus.PREPARING_TTS)
        already_completed_ids = {
            c.id for c in chunks if checkpoints.is_complete(c.id, STAGE_NARRATED)
        }
        completed_count = len(already_completed_ids)
        if completed_count > 0 and job.status is JobStatus.PREPARING_TTS:
            job = replace(job, chunk_current=completed_count)
            await self._jobs.save(job)

        pending = [
            chunk
            for chunk in chunks
            if chunk.id not in already_completed_ids
            and not self._in_failed_chapter(chunk, workspace)
        ]
        spoken_by_id = (
            await self._normalize_pending(job, pending, workspace) if job.normalize_text else {}
        )
        for chunk in pending:
            if self._in_failed_chapter(chunk, workspace):
                continue
            if job.normalize_text and chunk.id not in spoken_by_id:
                # In-flight normalizations already finished and are narrated below.
                # Do not start another LLM call once the budget is spent.
                raise _BudgetYield(job)
            if not job.normalize_text and self._budget_exhausted():
                raise _BudgetYield(job)
            self._active_chunk_id = chunk.id
            source = workspace / "chunks" / f"{chunk.id}.translated.txt"
            path = workspace / "chunks" / f"{chunk.id}.narrated.txt"
            if not checkpoints.is_complete(chunk.id, STAGE_NARRATED):
                spoken = spoken_by_id.get(chunk.id) or source.read_text(encoding="utf-8")
                try:
                    narrated = narrate_chunk(
                        spoken,
                        language=job.target_language,
                        processor=self._narration,
                    )
                except DomainError as exc:
                    if self._contain_failure(exc, chunk, JobStatus.PREPARING_TTS, workspace):
                        continue
                    raise
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(narrated, encoding="utf-8")
                checkpoints.record(chunk.id, STAGE_NARRATED, path)
            completed_count += 1
            if job.status is JobStatus.PREPARING_TTS:
                job = self._with_chunk_progress(job, chunk_current=completed_count)
                await self._jobs.save(job)
            logger.info(
                "pipeline_chunk_done",
                extra={"job_id": job.id, "chunk_id": chunk.id, "stage": STAGE_NARRATED},
            )
        return job

    async def _normalize_pending(
        self, job: Job, chunks: list[Chunk], workspace: Path
    ) -> dict[str, str]:
        """Normalize chunks with bounded concurrency; narration itself stays sequential.

        Workers stop taking new chunks once the run budget is spent. Tasks already
        started are allowed to finish so their output can be checkpointed.
        """
        if not chunks:
            return {}
        limit = min(
            self._translation_concurrency,
            getattr(self._text_normalizer, "max_concurrency", self._translation_concurrency),
        )
        spoken_by_id: dict[str, str] = {}
        lock = asyncio.Lock()
        queue: asyncio.Queue[Chunk] = asyncio.Queue()
        for chunk in chunks:
            queue.put_nowait(chunk)

        async def _one(chunk: Chunk) -> None:
            if self._in_failed_chapter(chunk, workspace):
                return
            source = workspace / "chunks" / f"{chunk.id}.translated.txt"
            text = source.read_text(encoding="utf-8")
            try:
                spoken = await self._normalize_for_speech(job, chunk, text, workspace)
                async with lock:
                    spoken_by_id[chunk.id] = spoken
                    done = len(spoken_by_id)
                logger.info(
                    "pipeline_chunk_normalized",
                    extra={
                        "job_id": job.id,
                        "chunk_id": chunk.id,
                        "done": done,
                        "total": len(chunks),
                    },
                )
                self._chapter_failure_streak = 0
            except Exception as exc:
                if self._contain_failure(exc, chunk, JobStatus.PREPARING_TTS, workspace):
                    return
                if self._active_chunk_id is None:
                    self._active_chunk_id = chunk.id
                raise

        async def _worker() -> None:
            while True:
                if self._budget_exhausted():
                    return
                try:
                    chunk = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                await _one(chunk)

        self._active_chunk_id = None
        worker_count = min(max(limit, 1), queue.qsize())
        tasks = [asyncio.create_task(_worker()) for _ in range(worker_count)]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return spoken_by_id

    async def _normalize_for_speech(
        self, job: Job, chunk: Chunk, text: str, workspace: Path
    ) -> str:
        if self._text_normalizer is None:
            raise DomainError(
                ErrorType.PROVIDER_CONFIGURATION_ERROR,
                "text normalization is not configured on this server",
            )
        path = workspace / "chunks" / f"{chunk.id}.normalized.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        digest_path = path.with_name(f"{chunk.id}.normalized.src.sha256")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        # A resumed job reuses its accepted output only if it was made from this exact text;
        # chunk ids survive re-chunking, so a stale file could otherwise pass the guard.
        if _nonempty(path):
            reused = path.read_text(encoding="utf-8")
            made_from_text = (
                digest_path.is_file() and digest_path.read_text(encoding="utf-8").strip() == digest
            )
            if made_from_text and normalization_problem(text, reused) is None:
                return reused
            path.unlink(missing_ok=True)
            digest_path.unlink(missing_ok=True)
        cache = self._artifact_cache
        if cache is not None and cache.fill_normalization(
            text=text,
            language=job.target_language,
            destination=path,
            job_id=job.id,
            chunk_id=chunk.id,
        ):
            cached = path.read_text(encoding="utf-8")
            # Entries written before the fidelity guard existed are checked too.
            if normalization_problem(text, cached) is None:
                digest_path.write_text(digest, encoding="utf-8")
                return cached
            path.unlink(missing_ok=True)
        normalizer = self._text_normalizer

        async def _normalize() -> str:
            return await normalizer.normalize(text, job.target_language)

        normalized = await with_chunk_retry(
            _normalize,
            policy=self._retry_policy,
            sleep=self._sleep,
            job_id=job.id,
            chunk_id=chunk.id,
            stage=STAGE_NARRATED,
        )
        problem = normalization_problem(text, normalized)
        if problem is not None:
            # Never narrate or cache an unfaithful rewrite; the original text is safe to read.
            logger.warning(
                "normalization_rejected",
                extra={"job_id": job.id, "chunk_id": chunk.id, "reason": problem},
            )
            return text
        path.write_text(normalized, encoding="utf-8")
        # Written after the output: a crash in between leaves no digest, so nothing is reused.
        digest_path.write_text(digest, encoding="utf-8")
        if cache is not None:
            cache.store_normalization(
                text=text,
                language=job.target_language,
                source=path,
                job_id=job.id,
                chunk_id=chunk.id,
            )
        return normalized

    async def _generate_audio(
        self,
        job: Job,
        chunks: list[Chunk],
        workspace: Path,
        checkpoints: CheckpointStore,
    ) -> Job:
        job = await self._reset_chunk_progress(job, JobStatus.GENERATING_AUDIO)
        ext = job.output_format.value
        settings = TTSSettings(speed=job.speed)
        lock = asyncio.Lock()
        already_completed_ids = {
            c.id
            for c in chunks
            if (
                checkpoints.is_complete(c.id, STAGE_TTS)
                and checkpoints.is_complete(c.id, STAGE_NORMALIZED)
            )
            # The chapter file is enough. Its chunk audio may have been cleaned up.
            or self._in_finished_chapter(c, workspace, checkpoints)
        }
        completed_count = len(already_completed_ids)
        if completed_count > 0 and job.status is JobStatus.GENERATING_AUDIO:
            job = replace(job, chunk_current=completed_count)
            await self._jobs.save(job)

        async def _process_chunk(chunk: Chunk) -> None:
            nonlocal job, completed_count
            if self._in_failed_chapter(chunk, workspace):
                return
            try:
                narrated_path = workspace / "chunks" / f"{chunk.id}.narrated.txt"
                narrated = narrated_path.read_text(encoding="utf-8")
                # Named after the output format, not the engine's container: VieNeu writes
                # WAV bytes here. FFmpeg probes content, and resume relies on this name.
                raw_path = workspace / "audio" / f"{chunk.id}.{ext}"
                uncached = chunk.id in self._uncached_chunk_ids
                if not checkpoints.is_complete(chunk.id, STAGE_TTS):

                    async def _pick() -> str:
                        await refresh_engine_voices(self._tts, backoff_seconds=0)
                        try:
                            return select_voice(self._tts, job.target_language, job.voice)
                        except DomainError as exc:
                            # Engine supports the language but listed no voices: its voice
                            # service is down, which is transient (retryable), not unsupported.
                            if (
                                exc.error_type is ErrorType.UNSUPPORTED_LANGUAGE
                                and self._tts.languages()
                                and not self._tts.all_voices()
                            ):
                                raise DomainError(
                                    ErrorType.TTS_FAILED, "voice service unavailable"
                                ) from exc
                            raise

                    selected_voice = await with_chunk_retry(
                        _pick,
                        policy=self._retry_policy,
                        sleep=self._sleep,
                        job_id=job.id,
                        chunk_id=chunk.id,
                        stage=STAGE_TTS,
                    )
                    filled = False
                    if self._artifact_cache is not None and not uncached:
                        filled = self._artifact_cache.fill_tts(
                            text=narrated,
                            source_language=job.source_language,
                            target_language=job.target_language,
                            voice=selected_voice,
                            settings=settings,
                            destination=raw_path,
                            job_id=job.id,
                            chunk_id=chunk.id,
                        )
                    if filled:
                        async with lock:
                            checkpoints.record(chunk.id, STAGE_TTS, raw_path)
                    else:

                        async def _synthesize(
                            narrated_text: str = narrated,
                            destination: Path = raw_path,
                            voice: str = selected_voice,
                        ) -> None:
                            artifact = await synthesize_chunk(
                                narrated_text,
                                language=job.target_language,
                                voice=voice,
                                settings=settings,
                                provider=self._tts,
                            )
                            _place_artifact(artifact.path, destination)
                            if not _nonempty(destination):
                                destination.unlink(missing_ok=True)
                                raise DomainError(ErrorType.TTS_FAILED, "tts failed")

                        await with_chunk_retry(
                            _synthesize,
                            policy=self._retry_policy,
                            sleep=self._sleep,
                            job_id=job.id,
                            chunk_id=chunk.id,
                            stage=STAGE_TTS,
                        )
                        async with lock:
                            checkpoints.record(chunk.id, STAGE_TTS, raw_path)
                        if self._artifact_cache is not None:
                            self._artifact_cache.store_tts(
                                text=narrated,
                                source_language=job.source_language,
                                target_language=job.target_language,
                                voice=selected_voice,
                                settings=settings,
                                source=raw_path,
                                job_id=job.id,
                                chunk_id=chunk.id,
                            )

                normalized_path = workspace / "audio" / f"{chunk.id}.normalized.{ext}"
                if not checkpoints.is_complete(chunk.id, STAGE_NORMALIZED):
                    await normalize_chunk(
                        self._audio,
                        raw_path,
                        normalized_path,
                        output_format=job.output_format,
                        bitrate_kbps=job.output_bitrate_kbps,
                    )
                    if not _nonempty(normalized_path):
                        raise DomainError(
                            ErrorType.AUDIO_PROCESSING_FAILED, "audio normalize failed"
                        )
                    if settings.speed != 1.0 and not getattr(self._tts, "honours_speed", True):
                        # Engine ignores `speed`: apply it as tempo (cache keeps raw audio).
                        sped = normalized_path.with_name(f"{chunk.id}.speed.{ext}")
                        await self._audio.adjust_tempo(
                            normalized_path,
                            sped,
                            settings.speed,
                            output_format=job.output_format,
                            bitrate_kbps=job.output_bitrate_kbps,
                        )
                        _place_artifact(sped, normalized_path)
                    async with lock:
                        checkpoints.record(chunk.id, STAGE_NORMALIZED, normalized_path)

                async with lock:
                    completed_count += 1
                    already_completed_ids.add(chunk.id)
                    if job.status is JobStatus.GENERATING_AUDIO:
                        job = self._with_chunk_progress(job, chunk_current=completed_count)
                        await self._jobs.save(job)
                    logger.info(
                        "pipeline_chunk_done",
                        extra={
                            "job_id": job.id,
                            "chunk_id": chunk.id,
                            "stage": "generating_audio",
                        },
                    )
                await self._assemble_chapters(
                    job, chunks, workspace, checkpoints, only_chunk_index=chunk.index
                )
                self._chapter_failure_streak = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._contain_failure(exc, chunk, JobStatus.GENERATING_AUDIO, workspace):
                    return
                if self._active_chunk_id is None:
                    self._active_chunk_id = chunk.id
                raise

        queue: asyncio.Queue[Chunk] = asyncio.Queue()
        for chunk in chunks:
            if chunk.id not in already_completed_ids:
                queue.put_nowait(chunk)

        await self._assemble_chapters(job, chunks, workspace, checkpoints)
        if queue.empty():
            return job

        self._active_chunk_id = None
        effective_concurrency = min(
            self._tts_concurrency,
            getattr(self._tts, "max_concurrency", self._tts_concurrency),
        )
        await self._drain_chunk_queue(
            queue,
            _process_chunk,
            worker_count=min(effective_concurrency, queue.qsize()),
        )
        await self._assemble_chapters(job, chunks, workspace, checkpoints)
        if self._budget_exhausted() and not queue.empty():
            raise _BudgetYield(job)
        return job

    def _chunks_for(
        self,
        text: str,
        workspace: Path,
        checkpoints: CheckpointStore,
        *,
        forget_on_plan: bool,
        legacy_if_in_flight: bool,
        narration: bool = False,
    ) -> list[Chunk]:
        """Reuse the saved split. A job already in flight without one keeps the old packer.

        The manifest is written once, with the plan, before any chunk work. A later
        deploy must not remap ``chunk-NNN`` checkpoints onto different text.
        """
        planned = load_narrate_plan(workspace)
        if planned is not None:
            if forget_on_plan:
                self._drop_stale_chapters(
                    workspace,
                    checkpoints,
                    _forget_chunks_whose_text_changed(workspace, checkpoints, planned),
                )
            return planned
        if legacy_if_in_flight and _legacy_chunk_progress(workspace, checkpoints):
            return chunk_source(text, max_chars=self._max_chars)
        if narration:
            source = prepared_narration_text(text)
            chunks, spans = plan_narration_chunks(text, max_chars=self._max_chars)
        else:
            source = text
            chunks, spans = plan_chapter_chunks(split_chapters(source), max_chars=self._max_chars)
        if not chunks:
            if source.strip():
                return chunk_source(source, max_chars=self._max_chars)
            return []
        if self._chapter_manifest_factory is not None and spans:
            store = self._chapter_manifest_factory(workspace)
            store.save(build_chapter_manifest(spans, max_chars=self._max_chars))
            self._forget_chapter_state()
        save_narrate_plan(workspace, chunks)
        if forget_on_plan:
            self._drop_stale_chapters(
                workspace,
                checkpoints,
                _forget_chunks_whose_text_changed(workspace, checkpoints, chunks),
            )
        return chunks

    async def _assemble_chapters(
        self,
        job: Job,
        chunks: list[Chunk],
        workspace: Path,
        checkpoints: CheckpointStore,
        *,
        only_chunk_index: int | None = None,
    ) -> None:
        manifest, store = self._chapter_state(workspace)
        if manifest is None or store is None or self._single_chapter:
            return

        def _contain(record: ChapterRecord, exc: DomainError) -> bool:
            return self._contain_chapter_failure(exc, record, JobStatus.GENERATING_AUDIO)

        isolating = self._isolates_chapters(manifest)
        async with self._chapter_lock:
            await assemble_ready_chapters(
                audio=self._audio,
                job=job,
                chunks=chunks,
                workspace=workspace,
                checkpoints=checkpoints,
                manifest=manifest,
                store=store,
                only_chunk_index=only_chunk_index,
                contain_failure=_contain if isolating else None,
            )

    def _isolates_chapters(self, manifest: ChapterManifest | None) -> bool:
        return (
            self._continue_past_failed_chapters
            and not self._single_chapter
            and manifest is not None
            and len(manifest.chapters) > 1
        )

    def _in_failed_chapter(self, chunk: Chunk, workspace: Path) -> bool:
        manifest, _ = self._chapter_state(workspace)
        if manifest is None or not self._isolates_chapters(manifest):
            return False
        record = manifest.record_for_chunk(chunk.index)
        return record is not None and record.status is ChapterStatus.FAILED

    def _in_finished_chapter(
        self, chunk: Chunk, workspace: Path, checkpoints: CheckpointStore
    ) -> bool:
        manifest, _ = self._chapter_state(workspace)
        record = None if manifest is None else manifest.record_for_chunk(chunk.index)
        return (
            record is not None
            and not self._single_chapter
            and record.status is ChapterStatus.READY
            and checkpoints.is_complete(chapter_checkpoint_id(record.ordinal), STAGE_CHAPTER)
        )

    def _contain_failure(
        self, exc: Exception, chunk: Chunk, stage: JobStatus, workspace: Path
    ) -> bool:
        """Fail only the chunk's chapter. False means the whole job has to stop."""
        if not isinstance(exc, DomainError):
            return False
        manifest, _ = self._chapter_state(workspace)
        if manifest is None or not self._isolates_chapters(manifest):
            return False
        record = manifest.record_for_chunk(chunk.index)
        return record is not None and self._contain_chapter_failure(exc, record, stage)

    def _contain_chapter_failure(
        self, exc: DomainError, record: ChapterRecord, stage: JobStatus
    ) -> bool:
        if exc.error_type in _BOOK_WIDE_ERRORS:
            return False
        if record.status is ChapterStatus.FAILED and record.error_stage is not None:
            # Another chunk of this chapter was already in flight when it failed.
            return True
        record.fail(exc.error_type.value, exc.message, stage=stage.value)
        if self._manifest is not None and self._manifest_store is not None:
            self._manifest_store.save(self._manifest)
        self._chapter_failure_streak += 1
        logger.warning(
            "pipeline_chapter_failed",
            extra={
                "chunk_id": chapter_checkpoint_id(record.ordinal),
                "error_type": exc.error_type.value,
                "stage": stage.value,
            },
        )
        return self._chapter_failure_streak < _MAX_CHAPTER_FAILURES_IN_A_ROW

    def _raise_for_failed_chapters(self, workspace: Path) -> None:
        manifest, _ = self._chapter_state(workspace)
        if manifest is None or not self._isolates_chapters(manifest):
            return
        summary = failed_chapters_summary(manifest)
        if summary is not None:
            error_type, message, stage = summary
            raise _ChaptersFailed(error_type, message, stage=stage)

    def _reopen_unfinished_chapters(self, workspace: Path) -> None:
        manifest, store = self._chapter_state(workspace)
        if manifest is None or store is None:
            return
        stuck = [
            item
            for item in manifest.chapters
            if item.status in {ChapterStatus.FAILED, ChapterStatus.GENERATING}
        ]
        for record in stuck:
            record.invalidate()
        if stuck:
            store.save(manifest)

    def _drop_stale_chapters(
        self,
        workspace: Path,
        checkpoints: CheckpointStore,
        chunk_indexes: list[int],
    ) -> None:
        factory = self._chapter_manifest_factory
        if factory is None or not chunk_indexes:
            return
        invalidate_chapters_for_chunks(
            checkpoints=checkpoints,
            store=factory(workspace),
            chunk_indexes=chunk_indexes,
        )
        self._forget_chapter_state()

    def _forget_chapter_state(self) -> None:
        """The next use loads the file once. Drop a copy taken before a rewrite."""
        self._manifest_bound = False
        self._manifest = None
        self._manifest_store = None

    def _chapter_state(
        self, workspace: Path
    ) -> tuple[ChapterManifest | None, ChapterManifestStore | None]:
        """Load the manifest once per run. Later chunks only update that object."""
        factory = self._chapter_manifest_factory
        if factory is None:
            return None, None
        if not self._manifest_bound:
            store = factory(workspace)
            self._manifest_store = store
            self._manifest = store.load()
            self._manifest_bound = True
        return self._manifest, self._manifest_store

    async def _merge(
        self, job: Job, chunks: list[Chunk], workspace: Path, checkpoints: CheckpointStore
    ) -> Job:
        ext = job.output_format.value
        chapter_files = self._files_for_cleaned_chapters(job, chunks, workspace, checkpoints)
        sources: list[Path] = []
        pause: Path | None = None
        for position, chunk in enumerate(chunks):
            if (
                job.mode is JobMode.NARRATE
                and self._chapter_pause_ms
                and position
                and chunk.chapter
                and chunk.chapter != chunks[position - 1].chapter
            ):
                if pause is None:
                    pause = workspace / "audio" / f"chapter-pause.{ext}"
                    await self._audio.generate_silence(
                        self._chapter_pause_ms,
                        pause,
                        output_format=job.output_format,
                        bitrate_kbps=job.output_bitrate_kbps,
                    )
                sources.append(pause)
            source = chapter_files.get(chunk.id) or (
                workspace / "audio" / f"{chunk.id}.normalized.{ext}"
            )
            if not sources or sources[-1] != source:
                sources.append(source)
        destination = workspace / f"output.{ext}"
        await merge_artifacts(
            self._audio,
            sources,
            destination,
            output_format=job.output_format,
            bitrate_kbps=job.output_bitrate_kbps,
        )
        if not _nonempty(destination):
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "audio merge failed")
        logger.info(
            "pipeline_merged",
            extra={"job_id": job.id, "chunk_id": None, "stage": "merging"},
        )
        return job

    def _files_for_cleaned_chapters(
        self,
        job: Job,
        chunks: list[Chunk],
        workspace: Path,
        checkpoints: CheckpointStore,
    ) -> dict[str, Path]:
        """Chunk id to chapter file, for finished chapters whose chunk audio is gone."""
        ext = job.output_format.value
        files: dict[str, Path] = {}
        manifest, _ = self._chapter_state(workspace)
        for record in manifest.chapters if manifest is not None else []:
            owned = [
                chunk for chunk in chunks if record.chunk_first <= chunk.index <= record.chunk_last
            ]
            if all(_nonempty(workspace / "audio" / f"{c.id}.normalized.{ext}") for c in owned):
                continue
            if not checkpoints.is_complete(chapter_checkpoint_id(record.ordinal), STAGE_CHAPTER):
                continue
            chapter_file = workspace / chapter_disk_name(record.ordinal, ext)
            files.update({chunk.id: chapter_file for chunk in owned})
        return files

    async def _map_audio[T, R](
        self, job: Job, items: list[T], work: Callable[[T], Awaitable[R]]
    ) -> list[R]:
        """``work`` for every item, a few at a time, with the results in order.

        Only a worker shutdown ends it early. It writes no checkpoints, so a yield at
        the run budget would count as a run without progress.
        """
        results: list[R] = []
        for start in range(0, len(items), self._tts_concurrency):
            if self._stop_requested():
                raise _BudgetYield(job)
            batch = items[start : start + self._tts_concurrency]
            tasks = [asyncio.ensure_future(work(item)) for item in batch]
            try:
                results.extend(await asyncio.gather(*tasks))
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
        return results

    async def _drain_chunk_queue(
        self,
        queue: asyncio.Queue[Chunk],
        process: Callable[[Chunk], Awaitable[None]],
        *,
        worker_count: int,
    ) -> None:
        """Run queued chunks. Past the deadline, finish in-flight work and stop pulling."""

        async def _worker() -> None:
            while True:
                if self._budget_exhausted():
                    return
                try:
                    chunk = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                await process(chunk)
                queue.task_done()

        count = min(max(worker_count, 0), queue.qsize())
        if count == 0:
            return
        tasks = [asyncio.create_task(_worker()) for _ in range(count)]
        try:
            await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    async def _begin_merge(self, job: Job, input_count: int) -> Job:
        if self._defer_heavy_step(input_count):
            raise _BudgetYield(job)
        return await self._advance(job, JobStatus.MERGING)

    def _budget_exhausted(self) -> bool:
        if self._stop_requested():
            return True
        deadline = self._deadline
        return deadline is not None and time.monotonic() >= deadline

    def _remaining_budget(self) -> float | None:
        if self._deadline is None:
            return None
        return self._deadline - time.monotonic()

    def _defer_heavy_step(self, input_count: int) -> bool:
        """Yield before merge only after this run recorded new checkpoints.

        Setup (parse, chunk, checkpoint stats) on a large book can consume the
        small tail of a fresh run. Deferring then, with no new checkpoint, makes
        every later run look stalled and the job fails before concat. A run that
        did not record anything always starts the merge.
        """
        checkpoints = self._checkpoints
        if checkpoints is None or checkpoints.entry_count() <= self._run_baseline:
            return False
        remaining = self._remaining_budget()
        window = self._budget_window
        if remaining is None or window is None or window <= 0:
            return False
        raw = max(120.0, 2.0 * max(input_count, 1))
        cap = window if window <= 5.0 else max(1.0, window - 5.0)
        estimate = min(raw, cap)
        if remaining >= estimate:
            return False
        return remaining + 1.0 < window

    def _with_chunk_progress(self, job: Job, *, chunk_current: int) -> Job:
        """Reset crash recovery when this run recorded a new checkpoint."""
        marker = job.progress_marker
        checkpoints = self._checkpoints
        if checkpoints is not None:
            live = checkpoints.entry_count()
            if live > self._run_baseline:
                marker = max(marker, live)
        recovery = 0 if marker > job.progress_marker else job.recovery_attempts
        return replace(
            job,
            chunk_current=chunk_current,
            progress_marker=marker,
            recovery_attempts=recovery,
        )

    async def _yield(self, job: Job, checkpoints: CheckpointStore) -> Job:
        fresh = await self._jobs.get(job.id)
        current = fresh if fresh is not None else job
        if is_terminal(current.status):
            return current
        marker = max(current.progress_marker, checkpoints.entry_count())
        if marker > self._run_baseline:
            stalled = 0
            recovery = 0
        elif self._stop_requested():
            # The server stopped this run, so it says nothing about the job.
            stalled = current.stalled_runs
            recovery = current.recovery_attempts
        else:
            stalled = current.stalled_runs + 1
            recovery = current.recovery_attempts
        current = replace(
            current,
            stalled_runs=stalled,
            recovery_attempts=recovery,
            progress_marker=marker,
            continue_requested=False,
        )
        if stalled >= self._max_stalled_runs:
            await self._jobs.save(current)
            return await self._fail(
                current,
                ErrorType.TIMEOUT,
                f"no progress in {self._max_stalled_runs} consecutive runs",
            )
        if current.run_count >= self._max_job_runs:
            await self._jobs.save(current)
            return await self._fail(
                current,
                ErrorType.TIMEOUT,
                f"job exceeded max runs ({self._max_job_runs})",
            )
        current = replace(current, continue_requested=True)
        await self._jobs.save(current)
        logger.info(
            "pipeline_yielded",
            extra={
                "chunk_current": current.chunk_current,
                "chunk_id": None,
                "chunk_total": current.chunk_total,
                "job_id": current.id,
                "status": current.status.value,
            },
        )
        return current

    async def _commit_progress(self, job: Job, checkpoints: CheckpointStore) -> Job:
        if job.status is JobStatus.FAILED:
            return job
        fresh = await self._jobs.get(job.id)
        current = fresh if fresh is not None else job
        if current.status is JobStatus.FAILED:
            return current
        marker = max(current.progress_marker, checkpoints.entry_count())
        updated = current
        changed = False
        if marker > self._run_baseline and (
            current.recovery_attempts != 0
            or current.stalled_runs != 0
            or current.progress_marker != marker
        ):
            updated = replace(
                updated,
                recovery_attempts=0,
                stalled_runs=0,
                progress_marker=marker,
            )
            changed = True
        elif marker > current.progress_marker:
            updated = replace(updated, progress_marker=marker)
            changed = True
        if updated.continue_requested:
            updated = replace(updated, continue_requested=False)
            changed = True
        if changed:
            await self._jobs.save(updated)
        return updated

    async def _advance(self, job: Job, status: JobStatus) -> Job:
        if is_at_or_past(job.status, status):
            return job
        assert_legal_transition(job.status, status, mode=job.mode)
        reset_progress = status in {
            JobStatus.TRANSLATING,
            JobStatus.PREPARING_TTS,
            JobStatus.GENERATING_AUDIO,
        }
        job = replace(
            job,
            status=status,
            chunk_current=0 if reset_progress else job.chunk_current,
            recovery_attempts=0,
        )
        await self._jobs.save(job)
        return job

    async def _reset_chunk_progress(self, job: Job, active_status: JobStatus) -> Job:
        if job.status is not active_status or job.chunk_current > 0:
            return job
        job = replace(job, chunk_current=0)
        await self._jobs.save(job)
        return job

    async def _touch_chunk(
        self,
        job: Job,
        chunk: Chunk,
        stage: str,
        *,
        active_status: JobStatus,
    ) -> Job:
        if job.status is active_status:
            job = self._with_chunk_progress(
                job,
                chunk_current=max(job.chunk_current, chunk.index),
            )
            await self._jobs.save(job)
        logger.info(
            "pipeline_chunk_done",
            extra={"job_id": job.id, "chunk_id": chunk.id, "stage": stage},
        )
        return job

    async def _fail(
        self, job: Job, error_type: ErrorType, message: str, *, stage: str | None = None
    ) -> Job:
        fresh = await self._jobs.get(job.id)
        current = fresh if fresh is not None else job
        stage = stage or current.status.value
        if current.status is not JobStatus.FAILED:
            assert_legal_transition(current.status, JobStatus.FAILED)
            current = replace(
                current,
                status=JobStatus.FAILED,
                error_type=error_type,
                message=message,
                error_stage=stage,
            )
            await self._jobs.save(current)
        job = current
        logger.info(
            "pipeline_failed",
            extra={
                "error_type": error_type.value,
                "job_id": job.id,
                "chunk_id": self._active_chunk_id,
                "stage": stage,
            },
        )
        return job


def _place_artifact(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.resolve() != destination.resolve():
        source.replace(destination)


def _nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _read_translated_units(
    chunks: list[Chunk], batches: list[list[int]], workspace: Path
) -> list[str]:
    units: list[str] = []
    for chunk, batch in zip(chunks, batches, strict=True):
        raw = (workspace / "chunks" / f"{chunk.id}.translated.txt").read_text(encoding="utf-8")
        parts = split_batch(raw, len(batch))
        if parts is None:
            raise DomainError(ErrorType.TRANSLATION_FAILED, "translated batch could not be split")
        units.extend(parts)
    return units


def _unsplittable_chunks(
    chunks: list[Chunk], batches: list[list[int]], workspace: Path
) -> list[Chunk]:
    """Chunks whose translated file is missing or does not split into its batch."""
    broken: list[Chunk] = []
    for chunk, batch in zip(chunks, batches, strict=True):
        path = workspace / "chunks" / f"{chunk.id}.translated.txt"
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            broken.append(chunk)
            continue
        if split_batch(raw, len(batch)) is None:
            broken.append(chunk)
    return broken


def _forget_subtitle_chunks(
    chunks: list[Chunk], workspace: Path, checkpoints: CheckpointStore
) -> None:
    """Drop a chunk and its per-line fallback results so the next pass redoes them."""
    stale: set[str] = set()
    for chunk in chunks:
        ids = [chunk.id]
        ids.extend(_sentence_id(chunk.id, index) for index in range(len(chunk.text.split("\n"))))
        stale.update(ids)
        for item in ids:
            (workspace / "chunks" / f"{item}.translated.txt").unlink(missing_ok=True)
    checkpoints.drop(chunk_ids=stale)


def _compose_subtitle_text(
    job: Job,
    doc: SubtitleDocument | None,
    groups: list[list[int]],
    layout: list[TextLine] | None,
    translated_units: list[str],
) -> str:
    if doc is not None:
        return render_document(doc, assign_cue_texts(doc.cues, groups, translated_units))
    fmt = job.document_format
    if fmt is None or fmt is DocumentFormat.TXT:
        return render_text_layout(layout or [], translated_units)
    cues: list[tuple[int, int, str]] = []
    cursor = 0
    for line in translated_units:
        pieces = split_long_line(line) or [line]
        for piece in pieces:
            duration = estimate_duration_ms(piece)
            cues.append((cursor, cursor + duration, piece))
            cursor += duration
    if not cues:
        raise DomainError(ErrorType.INVALID_INPUT, "text is required")
    return write_timed_document(fmt, cues)


def _sentence_id(chunk_id: str, index: int) -> str:
    return f"{chunk_id}.s{index:03d}"


def _one_line(translated: str, fallback: str) -> str:
    """Collapse a single-line translation onto one line; empty falls back to the source."""
    return " ".join(translated.split()) or fallback


def _batch_fits(source: str, path: Path) -> bool:
    expected = len([line for line in source.split("\n") if line.strip()])
    try:
        return split_batch(path.read_text(encoding="utf-8"), expected) is not None
    except OSError:
        return False


def _batches_from_plan(planned: list[Chunk], units: list[str]) -> list[list[int]] | None:
    """Unit indices per saved chunk, or ``None`` when the plan does not match ``units``."""
    batches: list[list[int]] = []
    cursor = 0
    for number, chunk in enumerate(planned, start=1):
        lines = chunk.text.split("\n")
        end = cursor + len(lines)
        if chunk.id != f"chunk-{number:03d}" or units[cursor:end] != lines:
            return None
        batches.append(list(range(cursor, end)))
        cursor = end
    return batches if cursor == len(units) else None
