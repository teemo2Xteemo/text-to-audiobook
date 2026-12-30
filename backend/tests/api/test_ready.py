from pathlib import Path

from fastapi.testclient import TestClient

from app.domain.jobs import QueueStats


class _Monitor:
    def __init__(self, queues: dict[str, QueueStats] | None) -> None:
        self._queues = queues

    def read(self) -> dict[str, QueueStats] | None:
        return self._queues


def test_ready_reports_workers_and_backlog(client: TestClient) -> None:
    client.app.state.queue_monitor = _Monitor(  # type: ignore[attr-defined]
        {"jobs": QueueStats(workers=0, waiting=4)}
    )
    response = client.get("/health/ready")
    # The API still accepts jobs without a worker, so this is for an alert, not a 503.
    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert body["queues"] == {"jobs": {"workers": 0, "waiting": 4}}
    assert body["disk_free_bytes"] > 0


def test_not_ready_without_redis_while_the_process_stays_healthy(client: TestClient) -> None:
    client.app.state.queue_monitor = _Monitor(None)  # type: ignore[attr-defined]
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert (response.json()["ready"], response.json()["redis"]) == (False, False)
    # A restart of the API would not bring Redis back.
    assert client.get("/health").status_code == 200


def test_not_ready_when_storage_is_gone(client: TestClient, tmp_path: Path) -> None:
    client.app.state.queue_monitor = _Monitor({})  # type: ignore[attr-defined]
    client.app.state.settings.storage_path = tmp_path / "missing"  # type: ignore[attr-defined]
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["storage_writable"] is False
