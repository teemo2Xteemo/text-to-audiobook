import uuid
from collections.abc import Sequence
from pathlib import Path
from shutil import rmtree

from app.domain.audio import AudioArtifact
from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import OutputFormat
from app.domain.ports import AudioProcessor

_STAGING_DIRECTORY = ".staging"


async def merge_artifacts(
    audio: AudioProcessor,
    sources: Sequence[Path],
    destination: Path,
    *,
    output_format: OutputFormat,
    bitrate_kbps: int,
) -> AudioArtifact:
    """Merge next to ``destination`` and swap it in, so a reader or a failure
    never sees a half-written file."""
    staging_root = destination.parent / _STAGING_DIRECTORY
    # The FFmpeg of a killed worker may still be writing, so never reuse its file.
    rmtree(staging_root, ignore_errors=True)
    staged = staging_root / uuid.uuid4().hex / destination.name
    try:
        await audio.merge(
            sources,
            staged,
            output_format=output_format,
            bitrate_kbps=bitrate_kbps,
        )
        if not staged.is_file() or staged.stat().st_size == 0:
            raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "audio merge failed")
        staged.replace(destination)
        return AudioArtifact(path=destination)
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError(ErrorType.AUDIO_PROCESSING_FAILED, "audio merge failed") from exc
    finally:
        rmtree(staging_root, ignore_errors=True)
