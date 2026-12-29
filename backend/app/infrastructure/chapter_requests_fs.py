"""Accepted chapter retries, one file each under ``jobs/<id>/chapter-requests/``.

The API adds a file and the worker removes it, so neither has to write the
manifest that the other one holds. A file that outlives its queue entry is
picked up at worker boot.
"""

from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path

from app.domain.chapters import ChapterRequest
from app.domain.errors import DomainError, ErrorType

logger = logging.getLogger(__name__)

_DIRECTORY = "chapter-requests"


class FilesystemChapterRequests:
    def __init__(self, workspace: Path) -> None:
        self._directory = workspace / _DIRECTORY

    def list(self) -> list[ChapterRequest]:
        """Oldest first."""
        if not self._directory.is_dir():
            return []
        requests: list[ChapterRequest] = []
        for path in self._directory.glob("[0-9]*.json"):
            try:
                requests.append(ChapterRequest.from_dict(json.loads(path.read_text("utf-8"))))
            except FileNotFoundError:
                continue  # The worker settled it between the listing and the read.
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                logger.warning("chapter_request_unreadable", extra={"path": path.name})
        return sorted(requests, key=lambda item: (item.requested_at, item.ordinal))

    def save(self, request: ChapterRequest) -> None:
        path = self._path(request.ordinal)
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(request.to_dict()), encoding="utf-8")
            temporary.replace(path)
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise DomainError(ErrorType.STORAGE_FAILED, "failed to save chapter retry") from exc

    def remove(self, ordinal: int) -> None:
        self._path(ordinal).unlink(missing_ok=True)

    def _path(self, ordinal: int) -> Path:
        return self._directory / f"{int(ordinal):04d}.json"
