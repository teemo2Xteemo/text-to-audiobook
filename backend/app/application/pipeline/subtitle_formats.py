"""Lossless SRT, WebVTT and ASS parse/render for translate-only jobs.

The narration parser drops sound-effect cues, strips tags and merges rolling
captions. This module keeps cue count, order, indices and timecodes, and
changes only the text that is translated.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence

from app.application.pipeline.parse import is_srt_document
from app.application.pipeline.parse_srt import (
    format_srt_timecode,
    is_sound_effect_line,
    is_strict_timecode_line,
    is_vtt_comment,
    is_vtt_text,
    parse_timecode_line,
)
from app.domain.subtitles import SUBTITLE_FORMATS, CueSlot, DocumentFormat, SubtitleDocument

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ASS_TAG_RE = re.compile(r"\{[^}]*\}")
_LEADING_OVERRIDE_RE = re.compile(r"^(?:\{[^}]*\})+")
_ASS_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{1,2})$")

_ASS_STYLE_FORMAT = (
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
    "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
    "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
    "MarginL, MarginR, MarginV, Encoding"
)
_ASS_STYLE = (
    "Style: Default,Arial,64,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
    "0,0,0,0,100,100,0,0,1,3,0,2,60,60,50,1"
)
_ASS_HEADER = (
    "[Script Info]\n"
    "ScriptType: v4.00+\n"
    "PlayResX: 1920\n"
    "PlayResY: 1080\n"
    "\n"
    "[V4+ Styles]\n"
    f"{_ASS_STYLE_FORMAT}\n"
    f"{_ASS_STYLE}\n"
    "\n"
    "[Events]\n"
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
)


def normalize_subtitle_text(text: str) -> str:
    """Drop a leading BOM and normalise newlines to ``\\n``."""
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n")


def detect_document_format(text: str) -> DocumentFormat:
    """Detect SRT, WebVTT or ASS by content. Anything else is plain text."""
    normalized = normalize_subtitle_text(text)
    if _is_ass_document(normalized):
        return DocumentFormat.ASS
    if _is_vtt_document(normalized):
        return DocumentFormat.VTT
    if is_srt_document(normalized):
        return DocumentFormat.SRT
    return DocumentFormat.TXT


def parse_document(text: str) -> SubtitleDocument | None:
    """Parse a subtitle document. Plain text returns ``None``."""
    normalized = normalize_subtitle_text(text)
    fmt = detect_document_format(normalized)
    if fmt not in SUBTITLE_FORMATS:
        return None
    if fmt is DocumentFormat.ASS:
        return _parse_ass(normalized)
    return _parse_timed(normalized, fmt)


def render_document(doc: SubtitleDocument, texts: Sequence[str]) -> str:
    """Replace each translatable cue. ``len(texts)`` must match the cue count.

    Passing a cue's own ``raw`` reproduces that cue. A different string is the
    translation: a leading override tag is reattached and the cue stays one line.
    """
    cues = doc.cues
    if len(texts) != len(cues):
        raise ValueError(f"expected {len(cues)} cue texts, got {len(texts)}")
    rendered: list[str] = []
    cue_index = 0
    for part in doc.parts:
        if isinstance(part, str):
            rendered.append(part)
            continue
        rendered.append(_render_cue(part, texts[cue_index], doc.format))
        cue_index += 1
    return "".join(rendered)


def write_timed_document(fmt: DocumentFormat, cues: Sequence[tuple[int, int, str]]) -> str:
    """Build a new timed subtitle from ``(start_ms, end_ms, text)`` cues."""
    if fmt is DocumentFormat.TXT:
        raise ValueError("txt output has no cue timing")
    if fmt is DocumentFormat.SRT:
        blocks = [
            f"{index}\n{format_srt_timecode(start)} --> {format_srt_timecode(end)}\n{text}\n"
            for index, (start, end, text) in enumerate(cues, start=1)
        ]
        return "\n".join(blocks)
    if fmt is DocumentFormat.VTT:
        blocks = [
            f"{_format_vtt_timecode(start)} --> {_format_vtt_timecode(end)}\n{_escape_vtt(text)}\n"
            for start, end, text in cues
        ]
        return "WEBVTT\n\n" + "\n".join(blocks)
    if fmt is DocumentFormat.ASS:
        lines = [
            (
                "Dialogue: 0,"
                f"{_format_ass_timecode(start)},{_format_ass_timecode(end)},Default,,0,0,0,,{text}"
            )
            for start, end, text in cues
        ]
        body = "\n".join(lines)
        if body:
            body += "\n"
        return _ASS_HEADER + body
    raise ValueError(f"unsupported document format: {fmt}")


def _is_ass_document(text: str) -> bool:
    has_section = False
    has_dialogue = False
    for line in text.split("\n"):
        stripped = line.strip().lower()
        if stripped in {"[script info]", "[events]"}:
            has_section = True
        if stripped.startswith("dialogue:"):
            has_dialogue = True
        if has_section and has_dialogue:
            return True
    return False


def _is_vtt_document(text: str) -> bool:
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        return stripped.upper().startswith("WEBVTT")
    return False


def _parse_timed(text: str, fmt: DocumentFormat) -> SubtitleDocument:
    parts: list[str | CueSlot] = []
    # A separator line may hold stray spaces or tabs. It still ends the cue.
    blocks = re.split(r"(\n(?:[ \t]*\n)+)", text)
    vtt = fmt is DocumentFormat.VTT
    after_cue = False
    index = 0
    while index < len(blocks):
        content = blocks[index]
        separator = blocks[index + 1] if index + 1 < len(blocks) else ""
        index += 2
        if content == "":
            if separator:
                parts.append(separator)
            continue
        cues = [] if _keep_block_raw(content, vtt=vtt) else _parse_cue_block(content, vtt=vtt)
        if cues:
            for position, (prefix, slot) in enumerate(cues):
                if position:
                    parts.append("\n")  # The blank line that was missing between the cues.
                parts.extend((prefix, slot))
        elif after_cue and not _keep_block_raw(content, vtt=vtt) and not content.strip().isdigit():
            # A blank line inside a cue: the text after it belongs to the same cue.
            gap, last = parts.pop(), parts.pop()
            assert isinstance(gap, str) and isinstance(last, CueSlot)
            parts.append(_make_slot(last.start_ms, last.end_ms, f"{last.raw}{gap}{content}"))
        else:
            parts.append(content)
        after_cue = isinstance(parts[-1], CueSlot)
        if separator:
            parts.append(separator)
    return SubtitleDocument(format=fmt, parts=tuple(parts))


def _keep_block_raw(content: str, *, vtt: bool) -> bool:
    if not vtt:
        return False
    first = content.lstrip("\ufeff").lstrip("\n").split("\n", 1)[0].strip()
    return is_vtt_comment(first) or (is_vtt_text(first) and "-->" not in content)


def _parse_cue_block(block: str, *, vtt: bool) -> list[tuple[str, CueSlot]]:
    """``(text before the cue's words, cue)`` pairs. More than one if a blank line is missing."""
    lines = re.findall(r"[^\n]*\n|[^\n]+", block)
    timings = [parse_timecode_line(line) for line in lines]
    at = [index for index, timing in enumerate(timings) if timing is not None]
    cues: list[tuple[str, CueSlot]] = []
    start = 0
    for position, index in enumerate(at):
        timing = timings[index]
        assert timing is not None
        end = len(lines)
        if position + 1 < len(at):
            end = at[position + 1]
            if end - 1 > index and lines[end - 1].strip().isdigit():
                end -= 1
        head = lines[index]
        if not is_strict_timecode_line(head):
            newline = "\n" if head.endswith("\n") else ""
            stamp = _format_vtt_timecode if vtt else format_srt_timecode
            head = f"{stamp(timing[0])} --> {stamp(timing[1])}{newline}"
        prefix = "".join(lines[start:index]) + head
        cues.append((prefix, _make_slot(*timing, "".join(lines[index + 1 : end]))))
        start = end
    return cues


def _parse_ass(text: str) -> SubtitleDocument:
    parts: list[str | CueSlot] = []
    pending: list[str] = []
    in_events = False
    field_names = [
        "layer",
        "start",
        "end",
        "style",
        "name",
        "marginl",
        "marginr",
        "marginv",
        "effect",
        "text",
    ]
    text_field = 9

    def flush() -> None:
        if pending:
            parts.append("".join(pending))
            pending.clear()

    logical = text.splitlines(keepends=True)
    for line in logical:
        stripped = line.rstrip("\n")
        section = stripped.strip().lower()
        if section.startswith("[") and section.endswith("]"):
            in_events = section == "[events]"
            pending.append(line)
            continue
        if in_events and section.startswith("format:"):
            names = [item.strip().lower() for item in stripped.split(":", 1)[1].split(",")]
            if names:
                field_names = names
                text_field = names.index("text") if "text" in names else len(names) - 1
            pending.append(line)
            continue
        if in_events and section.startswith("dialogue:"):
            parsed = _split_ass_dialogue(stripped, field_names, text_field)
            if parsed is None:
                pending.append(line)
                continue
            raw_prefix, slot = parsed
            newline = line[len(stripped) :]
            flush()
            parts.append(raw_prefix)
            parts.append(slot)
            if newline:
                pending.append(newline)
            continue
        pending.append(line)
    flush()
    return SubtitleDocument(format=DocumentFormat.ASS, parts=tuple(parts))


def _split_ass_dialogue(
    stripped: str, field_names: list[str], text_field: int
) -> tuple[str, CueSlot] | None:
    label, rest = stripped.split(":", 1)
    field_count = max(len(field_names), text_field + 1)
    fields = rest.split(",", field_count - 1)
    if len(fields) <= text_field:
        return None
    text_value = fields[text_field]
    raw_prefix = f"{label}:{','.join(fields[:text_field])},"
    start_ms = _ass_time_ms(_field(fields, field_names, "start"))
    end_ms = _ass_time_ms(_field(fields, field_names, "end"))
    layer = _field(fields, field_names, "layer").strip()
    style = _field(fields, field_names, "style").strip()
    track = f"{layer}|{style}"
    return raw_prefix, _make_slot(start_ms, end_ms, text_value, track=track)


def _field(fields: list[str], names: list[str], name: str) -> str:
    if name not in names:
        return ""
    index = names.index(name)
    if index >= len(fields):
        return ""
    return fields[index]


def _ass_time_ms(value: str) -> int:
    match = _ASS_TIME_RE.match(value.strip())
    if match is None:
        return 0
    hours, minutes, seconds, centis = (int(group) for group in match.groups())
    centis = centis * 10 if centis < 10 and len(match.group(4)) == 1 else centis
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + centis * 10


def _make_slot(start_ms: int, end_ms: int, raw: str, *, track: str = "") -> CueSlot:
    prefix_match = _LEADING_OVERRIDE_RE.match(raw)
    prefix = prefix_match.group(0) if prefix_match else ""
    cleaned = raw.replace("\\N", " ").replace("\\n", " ").replace("\\h", " ")
    cleaned = cleaned.replace("\n", " ")
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = _ASS_TAG_RE.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    text = " ".join(cleaned.split())
    translatable = bool(text) and not is_sound_effect_line(text)
    return CueSlot(
        start_ms=start_ms,
        end_ms=end_ms,
        text=text,
        raw=raw,
        prefix=prefix,
        translatable=translatable,
        track=track,
    )


def _render_cue(slot: CueSlot, text: str, fmt: DocumentFormat) -> str:
    if not slot.translatable or text == slot.raw:
        return slot.raw
    body = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if fmt is DocumentFormat.VTT:
        body = _escape_vtt(body)
    if slot.prefix and not body.startswith(slot.prefix):
        body = f"{slot.prefix}{body}"
    if slot.raw.endswith("\n"):
        body += "\n"
    return body


def _escape_vtt(text: str) -> str:
    """Cue text is parsed as markup by players, so ``<`` and ``&`` must be escaped."""
    return html.escape(text, quote=False)


def _format_vtt_timecode(ms: int) -> str:
    return format_srt_timecode(ms).replace(",", ".")


def _format_ass_timecode(ms: int) -> str:
    total = max(0, ms)
    hours = total // 3_600_000
    remainder = total % 3_600_000
    minutes = remainder // 60_000
    remainder %= 60_000
    seconds = remainder // 1000
    centis = (remainder % 1000) // 10
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centis:02d}"
