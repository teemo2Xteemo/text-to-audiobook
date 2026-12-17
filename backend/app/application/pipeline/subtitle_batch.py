"""Pack single-line translation units into provider batches."""

from __future__ import annotations

from collections.abc import Sequence

from app.application.pipeline.parse import is_divider_line, prepare_document_text
from app.domain.chunking import atomic_units

# One output line of a plain-text document: the unit indices whose translations
# make up the line, or literal text kept as-is (a blank line or a divider).
TextLine = tuple[int, ...] | str

BATCH_SEPARATOR = "\n"
_MIN_DURATION_MS = 1000
_MAX_DURATION_MS = 7000


def join_batch(units: Sequence[str]) -> str:
    return BATCH_SEPARATOR.join(units)


def split_batch(translated: str, expected: int) -> list[str] | None:
    """Split a provider response. ``None`` when the line count does not match."""
    lines = [line.strip() for line in translated.strip().split(BATCH_SEPARATOR)]
    lines = [line for line in lines if line]
    if len(lines) != expected:
        return None
    return lines


def pack_batches(units: Sequence[str], max_chars: int) -> list[list[int]]:
    """Consecutive unit indices whose joined length fits ``max_chars``.

    A unit longer than ``max_chars`` is its own batch.
    """
    limit = max(1, max_chars)
    batches: list[list[int]] = []
    current: list[int] = []
    current_len = 0
    for index, unit in enumerate(units):
        extra = len(unit) if not current else len(BATCH_SEPARATOR) + len(unit)
        if current and current_len + extra > limit:
            batches.append(current)
            current = [index]
            current_len = len(unit)
        else:
            current.append(index)
            current_len += extra
    if current:
        batches.append(current)
    return batches


def plan_text_units(text: str, max_chars: int) -> tuple[list[str], list[TextLine]]:
    """Split a plain-text document into translation units and its line layout.

    Blank lines and divider lines (``***``, ``----``) are kept verbatim and never
    sent to the provider. Each other line is collapsed onto one line. A line longer
    than ``max_chars`` is split into sentences (then at clause or word breaks), so
    no batch outgrows the provider limit; its translations are rejoined with a space.
    """
    limit = max(1, max_chars)
    lines = [line.rstrip() for line in prepare_document_text(text).split("\n")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    units: list[str] = []
    layout: list[TextLine] = []
    for line in lines:
        collapsed = " ".join(line.split())
        if not collapsed:
            layout.append("")
        elif is_divider_line(line):
            layout.append(line)
        else:
            pieces = [piece.strip() for piece in atomic_units(collapsed, limit)]
            pieces = [piece for piece in pieces if piece]
            layout.append(tuple(range(len(units), len(units) + len(pieces))))
            units.extend(pieces)
    return units, layout


def render_text_layout(layout: Sequence[TextLine], translated: Sequence[str]) -> str:
    """Rebuild a plain-text document from :func:`plan_text_units` output."""
    lines = [
        item if isinstance(item, str) else " ".join(translated[index] for index in item)
        for item in layout
    ]
    body = "\n".join(lines)
    return body + "\n" if body else ""


def estimate_duration_ms(text: str) -> int:
    """Rough cue length for text that has no source timing. Clamped to 1–7 s."""
    per_char = 70 if any(char.isspace() for char in text) else 200
    return max(_MIN_DURATION_MS, min(_MAX_DURATION_MS, len(text) * per_char))
