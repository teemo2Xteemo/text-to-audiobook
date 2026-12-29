import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from app.domain.audio import ChapterMark
from app.domain.jobs import OutputFormat
from app.infrastructure.ffmpeg import (
    m4b_argv,
    m4b_metadata,
    resolve_ffmpeg_executable,
    resolve_ffprobe_executable,
)
from app.infrastructure.ffmpeg_audio import FFmpegAudioProcessor


def test_metadata_escapes_titles_and_lists_every_chapter() -> None:
    text = m4b_metadata("A=B; #1", [ChapterMark("One\nline \\ two", 0, 1500)])
    assert text.startswith(";FFMETADATA1\n")
    assert "title=A\\=B\\; \\#1\n" in text
    assert "[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1500\n" in text
    assert "title=One line \\\\ two\n" in text


def test_argv_is_a_list_with_aac_and_faststart() -> None:
    argv = m4b_argv(
        Path("list.txt"), Path("meta.txt"), Path("out.m4b"), bitrate_kbps=64, executable="ffmpeg"
    )
    assert argv[0] == "ffmpeg"
    assert argv[argv.index("-c:a") + 1] == "aac"
    assert argv[argv.index("-b:a") + 1] == "64k"
    assert argv[argv.index("-movflags") + 1] == "+faststart"
    assert argv[-1] == "out.m4b"


@pytest.mark.skipif(
    resolve_ffmpeg_executable() is None or resolve_ffprobe_executable() is None,
    reason="needs ffmpeg",
)
def test_real_ffmpeg_writes_chapters_at_the_right_times(tmp_path: Path) -> None:
    audio = FFmpegAudioProcessor()
    progress: list[float] = []

    async def _build() -> tuple[list[ChapterMark], int]:
        marks: list[ChapterMark] = []
        sources: list[Path] = []
        start = 0
        for number, length in enumerate((1200, 2300, 800), start=1):
            source = tmp_path / f"{number:04d}.mp3"
            await audio.generate_silence(
                length, source, output_format=OutputFormat.MP3, bitrate_kbps=64
            )
            sources.append(source)
            end = start + await audio.get_duration_ms(source)
            marks.append(ChapterMark(f"Chương {number}: a=b", start, end))
            start = end
        await audio.export_m4b(
            sources,
            marks,
            tmp_path / "book.m4b",
            title="Truyện; thử",
            bitrate_kbps=64,
            timeout_seconds=60,
            on_progress=progress.append,
        )
        return marks, await audio.get_duration_ms(tmp_path / "book.m4b")

    marks, duration_ms = asyncio.run(_build())
    probe = subprocess.run(
        [
            str(resolve_ffprobe_executable()),
            "-v",
            "error",
            "-show_chapters",
            "-show_format",
            "-of",
            "json",
            str(tmp_path / "book.m4b"),
        ],
        check=True,
        capture_output=True,
    )
    data = json.loads(probe.stdout)
    assert [item["tags"]["title"] for item in data["chapters"]] == [mark.title for mark in marks]
    starts = [round(float(item["start_time"]) * 1000) for item in data["chapters"]]
    assert starts == [mark.start_ms for mark in marks]
    assert data["format"]["tags"]["title"] == "Truyện; thử"
    assert abs(duration_ms - marks[-1].end_ms) < 150
    assert progress and 0 < max(progress) <= 1
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "0001.mp3",
        "0002.mp3",
        "0003.mp3",
        "book.m4b",
    ]


def test_a_new_build_never_writes_into_the_folder_of_an_orphaned_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FFmpeg can outlive a killed worker and keep writing its own output file."""
    outputs: list[Path] = []

    async def fake_run(argv: list[str], **_kwargs: object) -> None:
        output = Path(argv[-1])
        outputs.append(output)
        output.write_bytes(b"m4b")

    monkeypatch.setattr("app.infrastructure.ffmpeg_audio.run_ffmpeg_argv", fake_run)
    leftover = tmp_path / "exports" / ".m4b" / "old" / "book.m4b"
    leftover.parent.mkdir(parents=True)
    leftover.write_bytes(b"half")
    destination = tmp_path / "exports" / "book.m4b"
    for _ in range(2):
        asyncio.run(
            FFmpegAudioProcessor(executable="ffmpeg").export_m4b(
                [tmp_path / "0001.mp3"],
                [ChapterMark("One", 0, 1000)],
                destination,
                title="Book",
                bitrate_kbps=64,
                timeout_seconds=5,
            )
        )
    assert outputs[0] != outputs[1]
    assert destination.read_bytes() == b"m4b"
    assert [path.name for path in destination.parent.iterdir()] == ["book.m4b"]
