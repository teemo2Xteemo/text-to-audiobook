from __future__ import annotations

import asyncio
import logging
import re
import uuid
import wave
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from shutil import rmtree

from app.domain.audio import AudioArtifact, ChapterMark
from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import OutputFormat
from app.infrastructure.ffmpeg import (
    NORMALIZE_CHANNELS,
    NORMALIZE_SAMPLE_RATE_HZ,
    concat_argv,
    ffprobe_duration_argv,
    m4b_argv,
    m4b_metadata,
    normalize_argv,
    resolve_ffmpeg_executable,
    resolve_ffprobe_executable,
    silence_argv,
    tempo_argv,
    write_concat_list,
)

logger = logging.getLogger(__name__)

DEFAULT_FFMPEG_TIMEOUT_SECONDS = 120.0
DEFAULT_FFPROBE_TIMEOUT_SECONDS = 30.0
DEFAULT_ENCODE_TIMEOUT_CEILING_SECONDS = 1800.0
# Wall-clock seconds allowed per second of audio for a long re-encode.
_ENCODE_TIMEOUT_FACTOR = 4.0


@contextmanager
def _staged(destination: Path) -> Iterator[Path]:
    """A path for FFmpeg to write to. It gets the final name only when the block succeeds.

    A resumed job reuses any non-empty file it finds, and FFmpeg writes a valid header
    first, so a killed encoder must not leave half a file under the final name.
    """
    # The suffix stays, because FFmpeg picks the container by it. The name keeps the
    # chunk id in front, so the usual cleanup also finds what a killed worker left.
    partial = destination.with_name(
        f"{destination.stem}.{uuid.uuid4().hex}.partial{destination.suffix}"
    )
    try:
        yield partial
        if not partial.is_file():
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "ffmpeg wrote no audio file")
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)


_WAV_SAMPLE_BYTES = 2
_SILENCE_BLOCK_FRAMES = NORMALIZE_SAMPLE_RATE_HZ * 10


def _write_silent_wav(path: Path, duration_ms: int) -> None:
    """Same format as ``normalize`` writes. A timed subtitle job needs one per gap, and
    starting FFmpeg takes far longer than writing the zeros."""
    frames = round(max(0, duration_ms) * NORMALIZE_SAMPLE_RATE_HZ / 1000)
    block = bytes(_SILENCE_BLOCK_FRAMES * NORMALIZE_CHANNELS * _WAV_SAMPLE_BYTES)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(NORMALIZE_CHANNELS)
        out.setsampwidth(_WAV_SAMPLE_BYTES)
        out.setframerate(NORMALIZE_SAMPLE_RATE_HZ)
        out.setnframes(frames)
        while frames > 0:
            count = min(frames, _SILENCE_BLOCK_FRAMES)
            out.writeframesraw(block[: count * NORMALIZE_CHANNELS * _WAV_SAMPLE_BYTES])
            frames -= count


def _wav_duration_ms(path: Path) -> int | None:
    """Duration from a PCM WAV header, or None when only ffprobe can tell."""
    if path.suffix.lower() != ".wav":
        return None
    try:
        with wave.open(str(path), "rb") as source:
            frames, rate = source.getnframes(), source.getframerate()
            data_bytes = frames * source.getnchannels() * source.getsampwidth()
    except (wave.Error, EOFError, OSError):
        return None
    # A streamed or cut file has a header that promises more than the file holds.
    if frames <= 0 or rate <= 0 or data_bytes > path.stat().st_size:
        return None
    return round(frames * 1000 / rate)


class FFmpegAudioProcessor:
    """Real FFmpeg normalize/merge/silence/duration/tempo for non-fake TTS."""

    def __init__(
        self,
        *,
        executable: str | None = None,
        ffprobe_executable: str | None = None,
        encode_timeout_ceiling_seconds: float = DEFAULT_ENCODE_TIMEOUT_CEILING_SECONDS,
    ) -> None:
        self._executable = executable
        self._ffprobe_executable = ffprobe_executable
        self._encode_timeout_ceiling_seconds = encode_timeout_ceiling_seconds

    async def normalize(
        self,
        source: Path,
        destination: Path,
        *,
        output_format: OutputFormat,
        bitrate_kbps: int,
        full_encode: bool = False,
    ) -> AudioArtifact:
        if not source.is_file():
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, f"Audio file not found: {source}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        if full_encode:
            timeout = await self._full_encode_timeout(source)
        else:
            timeout = DEFAULT_FFMPEG_TIMEOUT_SECONDS
        with _staged(destination) as partial:
            argv = normalize_argv(
                source,
                partial,
                output_format=output_format,
                bitrate_kbps=bitrate_kbps,
                executable=self._resolved_executable(),
            )
            await run_ffmpeg_argv(argv, timeout_seconds=timeout)
        return AudioArtifact(path=destination)

    async def merge(
        self,
        sources: Sequence[Path],
        destination: Path,
        *,
        output_format: OutputFormat,
        bitrate_kbps: int,
    ) -> AudioArtifact:
        del output_format, bitrate_kbps
        if not sources:
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "cannot merge empty audio sources")
        for src in sources:
            if not src.is_file():
                raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, f"Audio file not found: {src}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        list_file = destination.parent / (destination.name + ".concat.txt")
        write_concat_list(list_file, sources)
        with _staged(destination) as partial:
            argv = concat_argv(list_file, partial, executable=self._resolved_executable())
            await run_ffmpeg_argv(argv, timeout_seconds=self.merge_timeout_seconds(sources))
        return AudioArtifact(path=destination)

    async def get_duration_ms(self, path: Path) -> int:
        if not path.is_file():
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, f"Audio file not found: {path}")
        known = await asyncio.to_thread(_wav_duration_ms, path)
        if known is not None:
            return known
        argv = ffprobe_duration_argv(path, executable=self._resolved_ffprobe_executable())
        output = await run_ffprobe_argv(argv)
        try:
            sec = float(output)
        except ValueError as exc:
            raise DomainError(
                ErrorType.AUDIO_PROCESSING_FAILED,
                f"ffprobe returned non-numeric duration: {output!r}",
            ) from exc
        return int(round(sec * 1000))

    async def generate_silence(
        self,
        duration_ms: int,
        destination: Path,
        *,
        output_format: OutputFormat,
        bitrate_kbps: int,
    ) -> AudioArtifact:
        destination.parent.mkdir(parents=True, exist_ok=True)
        if output_format is OutputFormat.WAV:
            with _staged(destination) as partial:
                await asyncio.to_thread(_write_silent_wav, partial, duration_ms)
            return AudioArtifact(path=destination)
        timeout = scaled_subprocess_timeout_seconds(
            max(duration_ms, 0) / 1000.0,
            ceiling_seconds=self._encode_timeout_ceiling_seconds,
        )
        with _staged(destination) as partial:
            argv = silence_argv(
                duration_ms,
                partial,
                output_format=output_format,
                bitrate_kbps=bitrate_kbps,
                executable=self._resolved_executable(),
            )
            await run_ffmpeg_argv(argv, timeout_seconds=timeout)
        return AudioArtifact(path=destination)

    async def adjust_tempo(
        self,
        source: Path,
        destination: Path,
        factor: float,
        *,
        output_format: OutputFormat,
        bitrate_kbps: int,
    ) -> AudioArtifact:
        if not source.is_file():
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, f"Audio file not found: {source}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with _staged(destination) as partial:
            try:
                argv = tempo_argv(
                    source,
                    partial,
                    factor,
                    output_format=output_format,
                    bitrate_kbps=bitrate_kbps,
                    executable=self._resolved_executable(),
                )
            except ValueError as exc:
                raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, str(exc)) from exc
            await run_ffmpeg_argv(argv)
        return AudioArtifact(path=destination)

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
    ) -> AudioArtifact:
        if not sources:
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "cannot merge empty audio sources")
        # One folder per build: the FFmpeg of a killed worker may still be writing the
        # previous one, and two writers on one file make a broken book.
        staging_root = destination.parent / ".m4b"
        rmtree(staging_root, ignore_errors=True)
        staging = staging_root / uuid.uuid4().hex
        staging.mkdir(parents=True, exist_ok=True)
        list_file = staging / "sources.txt"
        metadata_file = staging / "metadata.txt"
        encoded = staging / destination.name
        total_ms = chapters[-1].end_ms if chapters else 0
        try:
            write_concat_list(list_file, sources)
            metadata_file.write_text(m4b_metadata(title, chapters), encoding="utf-8")
            argv = m4b_argv(
                list_file,
                metadata_file,
                encoded,
                bitrate_kbps=bitrate_kbps,
                executable=self._resolved_executable(),
            )

            def _on_line(line: str) -> None:
                key, _, value = line.partition("=")
                if key == "out_time_us" and value.isdigit() and total_ms and on_progress:
                    on_progress(min(1.0, int(value) / 1000 / total_ms))

            await run_ffmpeg_argv(argv, timeout_seconds=timeout_seconds, on_line=_on_line)
            encoded.replace(destination)
        finally:
            rmtree(staging_root, ignore_errors=True)
        return AudioArtifact(path=destination)

    def _resolved_executable(self) -> str:
        if self._executable is not None:
            return self._executable
        found = resolve_ffmpeg_executable()
        if found is None:
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "ffmpeg is not available")
        return found

    def _resolved_ffprobe_executable(self) -> str:
        if self._ffprobe_executable is not None:
            return self._ffprobe_executable
        found = resolve_ffprobe_executable()
        if found is None:
            if self._executable is not None:
                candidate = Path(self._executable).with_name("ffprobe")
                if candidate.is_file():
                    return str(candidate)
                candidate_exe = Path(self._executable).with_name("ffprobe.exe")
                if candidate_exe.is_file():
                    return str(candidate_exe)
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "ffprobe is not available")
        return found

    def merge_timeout_seconds(self, sources: Sequence[Path]) -> float:
        """Scale concat time with input count and payload size, capped by the encode ceiling.

        Probing every input with ffprobe is too expensive for thousands of chunks.
        Byte size is a stand-in for duration (16 KB/s is a slow-disk lower bound).
        """
        count_timeout = max(DEFAULT_FFMPEG_TIMEOUT_SECONDS, 2.0 * len(sources))
        total_bytes = 0
        for source in sources:
            try:
                total_bytes += source.stat().st_size
            except OSError:
                continue
        estimated_seconds = total_bytes / 16_000 if total_bytes else 0.0
        duration_timeout = scaled_subprocess_timeout_seconds(
            estimated_seconds,
            ceiling_seconds=self._encode_timeout_ceiling_seconds,
        )
        raw = max(count_timeout, duration_timeout)
        ceiling = self._encode_timeout_ceiling_seconds
        if ceiling <= 0:
            return raw
        return min(raw, ceiling)

    async def _full_encode_timeout(self, source: Path) -> float:
        try:
            duration_ms = await self.get_duration_ms(source)
        except DomainError:
            ceiling = self._encode_timeout_ceiling_seconds
            unknown = {"timeout_ceiling": ceiling}
            logger.warning("ffmpeg_encode_duration_unknown", extra=unknown)
            if ceiling > 0:
                return ceiling
            return DEFAULT_FFMPEG_TIMEOUT_SECONDS
        return scaled_subprocess_timeout_seconds(
            duration_ms / 1000.0,
            ceiling_seconds=self._encode_timeout_ceiling_seconds,
        )


_PATH_PATTERN = re.compile(r"(?:/|[a-zA-Z]:[\\/])(?:[^\s:?*\"<>|\r\n]+[\\/])+[^\s:?*\"<>|\r\n]+")
_POINTER_PATTERN = re.compile(r"\b0x[0-9a-fA-F]+\b")


def sanitize_ffmpeg_stderr(stderr_text: str) -> str:
    """Sanitize FFmpeg/FFprobe stderr for client-facing error messages.

    Redacts absolute filesystem paths and memory addresses to prevent information leakage,
    while preserving the operational error diagnosis.
    """
    if not stderr_text:
        return ""
    cleaned = _POINTER_PATTERN.sub("<addr>", stderr_text)
    cleaned = _PATH_PATTERN.sub("<path>", cleaned)
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    if not lines:
        return ""
    if len(lines) >= 2 and len(f"{lines[-2]} · {lines[-1]}") <= 200:
        return f"{lines[-2]} · {lines[-1]}"
    return lines[-1][:200]


def scaled_subprocess_timeout_seconds(
    duration_seconds: float,
    *,
    ceiling_seconds: float,
    floor_seconds: float = DEFAULT_FFMPEG_TIMEOUT_SECONDS,
) -> float:
    """Timeout for one ffmpeg re-encode of ``duration_seconds`` of audio.

    Short inputs stay at ``floor_seconds``. Longer inputs scale by
    ``_ENCODE_TIMEOUT_FACTOR`` and stop at ``ceiling_seconds`` (the worker
    job timeout). A ceiling below the floor is itself the limit.
    """
    duration = duration_seconds if duration_seconds > 0 else 0.0
    scaled = max(floor_seconds, duration * _ENCODE_TIMEOUT_FACTOR)
    if ceiling_seconds <= 0:
        return floor_seconds
    if ceiling_seconds < floor_seconds:
        return ceiling_seconds
    return min(scaled, ceiling_seconds)


async def _read_output(
    process: asyncio.subprocess.Process, on_line: Callable[[str], None] | None
) -> bytes:
    """Wait for the process and return stderr. ``on_line`` sees stdout as it arrives."""
    if on_line is None:
        _, stderr = await process.communicate()
        return stderr

    async def _lines() -> None:
        assert process.stdout is not None
        async for raw in process.stdout:
            on_line(raw.decode("utf-8", errors="replace").strip())

    assert process.stderr is not None
    _, stderr = await asyncio.gather(_lines(), process.stderr.read())
    await process.wait()
    return stderr


async def run_ffmpeg_argv(
    argv: Sequence[str],
    timeout_seconds: float = DEFAULT_FFMPEG_TIMEOUT_SECONDS,
    *,
    on_line: Callable[[str], None] | None = None,
) -> None:
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "ffmpeg is not available") from exc
    try:
        stderr = await asyncio.wait_for(_read_output(process, on_line), timeout=timeout_seconds)
    except TimeoutError:
        process.kill()
        await process.wait()
        extra_ctx = {"argv": list(argv), "timeout": timeout_seconds}
        logger.error("ffmpeg_timed_out", extra=extra_ctx)
        msg_timeout = "ffmpeg timed out after " + str(int(timeout_seconds)) + "s"
        raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, msg_timeout) from None
    except BaseException:
        # The worker timeout or a cancel must not leave the encoder running.
        if process.returncode is None:
            process.kill()
        raise
    if process.returncode != 0:
        err_msg = stderr.decode("utf-8", errors="replace").strip()
        extra_fail = {"argv": list(argv), "stderr": err_msg}
        logger.error("ffmpeg_execution_failed", extra=extra_fail)
        sanitized = sanitize_ffmpeg_stderr(err_msg)
        msg = ("ffmpeg failed: " + sanitized) if sanitized else "ffmpeg failed"
        raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, msg)


async def run_ffprobe_argv(
    argv: Sequence[str],
    timeout_seconds: float = DEFAULT_FFPROBE_TIMEOUT_SECONDS,
) -> str:
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "ffprobe is not available") from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        process.kill()
        await process.wait()
        extra_ctx = {"argv": list(argv), "timeout": timeout_seconds}
        logger.error("ffprobe_timed_out", extra=extra_ctx)
        msg_timeout = "ffprobe timed out after " + str(int(timeout_seconds)) + "s"
        raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, msg_timeout) from None
    if process.returncode != 0:
        err_msg = stderr.decode("utf-8", errors="replace").strip()
        extra_fail = {"argv": list(argv), "stderr": err_msg}
        logger.error("ffprobe_execution_failed", extra=extra_fail)
        sanitized = sanitize_ffmpeg_stderr(err_msg)
        msg = ("ffprobe failed: " + sanitized) if sanitized else "ffprobe failed"
        raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, msg)
    return stdout.decode("utf-8", errors="replace").strip()
