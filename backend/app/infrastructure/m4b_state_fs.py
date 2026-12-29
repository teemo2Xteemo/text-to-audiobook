"""Atomic ``exports/m4b.json`` for one job workspace."""

from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path

from app.domain.errors import DomainError, ErrorType
from app.domain.m4b import M4bState, M4bStatus

logger = logging.getLogger(__name__)


class FilesystemM4bState:
    def __init__(self, workspace: Path) -> None:
        self._path = workspace / "exports" / "m4b.json"

    def load(self) -> M4bState:
        try:
            return M4bState.from_dict(json.loads(self._path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return M4bState(M4bStatus.ABSENT)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            logger.warning("m4b_state_unreadable", extra={"path": self._path.name})
            return M4bState(M4bStatus.ABSENT)

    def save(self, state: M4bState) -> None:
        temporary = self._path.with_name(f".{self._path.name}.{uuid.uuid4().hex}.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(state.to_dict(), ensure_ascii=False), encoding="utf-8")
            temporary.replace(self._path)
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise DomainError(ErrorType.STORAGE_FAILED, "failed to write m4b state") from exc
