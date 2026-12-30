import json
import logging
from collections.abc import Iterator

import pytest

from app.config.logging import JsonFormatter, configure_logging


@pytest.fixture(autouse=True)
def _restore_app_logger() -> Iterator[None]:
    logger = logging.getLogger("app")
    handlers, level = list(logger.handlers), logger.level
    yield
    logger.handlers[:] = handlers
    logger.setLevel(level)


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().err.splitlines()]


def test_info_logs_are_printed_as_json_with_their_extra_fields(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    logging.getLogger("app.workers.runner").info(
        "pipeline_started", extra={"job_id": "job-1", "chunk_id": None}
    )
    [line] = _lines(capsys)
    assert line["event"] == "pipeline_started"
    assert line["level"] == "INFO"
    assert line["logger"] == "app.workers.runner"
    assert line["job_id"] == "job-1"
    assert line["chunk_id"] is None
    assert str(line["time"]).endswith("+00:00")


def test_configuring_twice_prints_each_line_once(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO")
    configure_logging("INFO")
    logging.getLogger("app.x").info("once")
    assert len(_lines(capsys)) == 1


def test_level_hides_lower_records(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("WARNING")
    logging.getLogger("app.x").info("quiet")
    assert _lines(capsys) == []


def test_exception_and_unserializable_extra_stay_on_one_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("INFO")
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logging.getLogger("app.x").exception("failed", extra={"path": object()})
    [line] = _lines(capsys)
    assert "RuntimeError: boom" in str(line["exception"])
    assert "object" in str(line["path"])


def test_extra_cannot_replace_the_core_fields() -> None:
    record = logging.makeLogRecord({"msg": "real", "levelname": "INFO", "event": "fake"})
    assert json.loads(JsonFormatter().format(record))["event"] == "real"
