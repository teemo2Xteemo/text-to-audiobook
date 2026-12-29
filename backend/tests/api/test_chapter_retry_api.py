from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.application.jobs import JobService
from app.config.settings import Settings
from app.domain.chapters import ChapterManifest, ChapterRecord, ChapterStatus
from app.domain.jobs import Job, JobStatus, OutputFormat
from app.infrastructure.chapter_manifest_fs import FilesystemChapterManifest
from app.infrastructure.chapter_requests_fs import FilesystemChapterRequests
from app.infrastructure.fs_storage import FilesystemJobStorage
from app.main import create_app
from tests.fakes import InMemoryJobStore, InMemoryQueue

_ID = "11111111-1111-1111-1111-111111111111"


def _record(ordinal: int, status: ChapterStatus) -> ChapterRecord:
    return ChapterRecord(
        ordinal=ordinal,
        kind="chapter",
        chapter_number=ordinal,
        title_source=f"Chapter {ordinal}",
        title=f"Chapter {ordinal}",
        chunk_first=ordinal,
        chunk_last=ordinal,
        status=status,
    )


@pytest.fixture
def queue() -> InMemoryQueue:
    return InMemoryQueue()


@pytest.fixture
def client(tmp_path: Path, queue: InMemoryQueue) -> TestClient:
    disk = FilesystemJobStorage(tmp_path)
    store = InMemoryJobStore()
    _save(tmp_path, store, JobStatus.FAILED)
    workspace = tmp_path / "jobs" / _ID
    FilesystemChapterManifest(workspace).save(
        ChapterManifest(
            version=1,
            max_chars=1200,
            chapter_aware=True,
            detector="v2",
            chapters=[_record(1, ChapterStatus.READY), _record(2, ChapterStatus.FAILED)],
        )
    )
    (workspace / "chapters").mkdir()
    (workspace / "chapters/0001.mp3").write_bytes(b"one")
    app = create_app(Settings(_env_file=None, storage_path=tmp_path))
    app.state.job_service = JobService(
        jobs=store,
        source_storage=disk,
        queue=queue,
        output_bitrate_kbps=128,
        storage_path=tmp_path,
        disk_jobs=disk,
        chapter_manifest_factory=FilesystemChapterManifest,
        chapter_requests_factory=FilesystemChapterRequests,
    )
    app.state.store = store
    return TestClient(app)


def _save(tmp_path: Path, store: InMemoryJobStore, status: JobStatus) -> None:
    job = Job(
        id=_ID,
        status=status,
        source_language="en-US",
        target_language="en-US",
        voice=None,
        speed=1.0,
        output_format=OutputFormat.MP3,
        output_bitrate_kbps=128,
    )
    asyncio.run(FilesystemJobStorage(tmp_path).save_job(job))
    asyncio.run(store.save(job))


def _retry(client: TestClient, ordinal: object, body: dict[str, object] | None = None):  # type: ignore[no-untyped-def]
    return client.post(f"/api/jobs/{_ID}/chapters/{ordinal}/retry", json=body)


def test_failed_chapter_is_accepted_without_a_body(
    client: TestClient, queue: InMemoryQueue
) -> None:
    response = _retry(client, 2)
    assert response.status_code == 202
    assert response.json() == {"job_id": _ID, "ordinal": 2, "status": "generating"}
    assert queue.chapter_job_ids == [_ID]
    listed = client.get(f"/api/jobs/{_ID}/chapters").json()
    assert [item["status"] for item in listed["items"]] == ["ready", "generating"]
    assert listed["regenerating"] == 1
    only = client.get(f"/api/jobs/{_ID}/chapters", params={"status": "generating"}).json()
    assert [item["ordinal"] for item in only["items"]] == [2]


def test_ready_chapter_needs_force_and_stays_downloadable(client: TestClient) -> None:
    refused = _retry(client, 1)
    assert refused.status_code == 409
    assert refused.json()["message"] == "chapter is already ready"
    assert _retry(client, 1, {"force": True}).status_code == 202
    item = client.get(f"/api/jobs/{_ID}/chapters").json()["items"][0]
    assert item["status"] == "generating"
    assert item["generation"] == 1
    assert item["download_url"] == f"/api/jobs/{_ID}/chapters/1/audio"
    assert client.get(item["download_url"]).content == b"one"


def test_stages_choose_whether_to_translate_again(client: TestClient, tmp_path: Path) -> None:
    body = {"force": True, "stages": ["translate", "tts"]}
    assert _retry(client, 1, body).status_code == 202
    (request,) = FilesystemChapterRequests(tmp_path / "jobs" / _ID).list()
    assert request.force is True
    assert request.retranslate is True
    assert _retry(client, 1, {"stages": ["merge"]}).status_code == 400


def test_unknown_chapter_and_running_job(client: TestClient, tmp_path: Path) -> None:
    assert _retry(client, 9).status_code == 404
    assert _retry(client, "x").status_code == 400
    _save(tmp_path, client.app.state.store, JobStatus.GENERATING_AUDIO)  # type: ignore[attr-defined]
    response = _retry(client, 2)
    assert response.status_code == 409
    assert response.json()["message"] == "job is still running"


def test_whole_job_retry_is_a_conflict_while_a_chapter_waits(client: TestClient) -> None:
    _retry(client, 2)
    response = client.post(f"/api/jobs/{_ID}/retry")
    assert response.status_code == 409
    assert response.json()["message"] == "a chapter is still being generated"
