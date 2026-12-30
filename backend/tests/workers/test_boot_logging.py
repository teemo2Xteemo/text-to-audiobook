import json
import logging
from pathlib import Path

import pytest

from app.config.settings import Settings
from app.main import create_app
from app.workers import runner


@pytest.mark.parametrize("entry", ["api", "worker"])
def test_entry_points_print_app_info_logs(
    entry: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    logging.getLogger("app").handlers.clear()
    settings = Settings(_env_file=None, storage_path=tmp_path, reconcile_interval_seconds=0)
    if entry == "api":
        create_app(settings)
    else:
        monkeypatch.setattr(runner, "Settings", lambda: settings)
        monkeypatch.setattr(runner, "clean_cache_if_due", lambda _settings: None)
        monkeypatch.setattr(runner, "_listen", lambda _settings: None)
        runner.boot()
        capsys.readouterr()
    logging.getLogger("app.anything").info("hello", extra={"job_id": "j"})
    [line] = [json.loads(text) for text in capsys.readouterr().err.splitlines()]
    assert (line["event"], line["job_id"]) == ("hello", "j")
