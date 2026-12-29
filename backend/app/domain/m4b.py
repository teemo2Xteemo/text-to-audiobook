"""State of the optional single-file audiobook export."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum

from app.domain.chapters import ChapterManifest


class M4bStatus(StrEnum):
    ABSENT = "absent"
    BUILDING = "building"
    READY = "ready"
    # A chapter was read again after the file was built.
    STALE = "stale"
    FAILED = "failed"


@dataclass(frozen=True)
class M4bState:
    status: M4bStatus
    # Chapter files the build used. See ``chapters_signature``.
    signature: str = ""
    progress: float = 0.0
    message: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status.value,
            "signature": self.signature,
            "progress": self.progress,
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> M4bState:
        message = data.get("message")
        return cls(
            status=M4bStatus(str(data["status"])),
            signature=str(data.get("signature") or ""),
            progress=float(data.get("progress") or 0.0),  # type: ignore[arg-type]
            message=str(message) if message else None,
        )


def chapters_signature(manifest: ChapterManifest) -> str:
    """Changes when any chapter file is replaced."""
    parts = [
        f"{item.ordinal}:{item.generation}:{item.duration_ms}:{item.size_bytes}:{item.title}"
        for item in manifest.chapters
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
