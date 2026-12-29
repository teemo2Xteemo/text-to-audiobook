from __future__ import annotations

import json
from pathlib import Path

import charset_normalizer
from fastapi import Request, UploadFile
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.errors import validation_message
from app.api.schemas import CreateJobJsonBody
from app.application.jobs import CreateJobCommand
from app.config.settings import Settings
from app.domain.audio import SPEED_DEFAULT
from app.domain.errors import DomainError, ErrorType
from app.domain.jobs import JobMode, OutputFormat, SrtTiming

_JSON_CONTENT = "application/json"
_MULTIPART_CONTENT = "multipart/form-data"
# Extra bytes allowed on the raw HTTP body so multipart framing fits around a
# story that is itself at MAX_UPLOAD_BYTES. The story text is still measured
# as exact UTF-8 bytes. A JSON body can be larger than the text because of
# quoting, so a paste the UI accepted can still be 413 when the envelope
# exceeds this allowance.
MULTIPART_OVERHEAD = 4096
_MULTIPART_OVERHEAD = MULTIPART_OVERHEAD
_READ_CHUNK = 64 * 1024
_ALLOWED_FILE_MIME = frozenset(
    {
        "application/octet-stream",
        "application/x-subrip",
        "text/plain",
        "text/vtt",
        "text/x-ssa",
    }
)
_ALLOWED_ENCODINGS = frozenset(
    {
        "gb18030",
        "gbk",
        "gb2312",
        "big5",
        "big5hkscs",
        "cp950",
        "shift_jis",
        "cp932",
        "euc-kr",
        "euc_kr",
        "cp949",
        "cp1258",
        "windows-1258",
        "windows-1252",
        "cp1252",
        "latin-1",
        "latin_1",
        "iso-8859-1",
        "iso8859-1",
    }
)
_CHINESE_ENCODINGS = frozenset({"gb18030", "gbk", "gb2312", "big5", "big5hkscs", "cp950"})
_LATIN_ENCODINGS = frozenset(
    {"latin_1", "latin-1", "iso8859_1", "iso-8859-1", "cp1252", "windows-1252"}
)


def _select_charset_match(
    matches: charset_normalizer.CharsetMatches,
) -> charset_normalizer.CharsetMatch | None:
    # If an alternative candidate in Chinese encodings has pure CJK ideographs
    # and zero Hangul syllables, disambiguate against false-positive CP949 collisions
    # on tiny Chinese snippets. Otherwise, legitimate Korean mixed script (국한문혼용 /
    # Hangul + Hanja) is allowed.
    has_pure_cjk_candidate = any(
        m.encoding.lower().replace("-", "_") in _CHINESE_ENCODINGS
        and "CJK Unified Ideographs" in m.alphabets
        and "Hangul Syllables" not in m.alphabets
        for m in matches
    )

    for m in matches:
        enc = m.encoding.lower().replace("-", "_")
        if enc not in _ALLOWED_ENCODINGS and m.encoding.lower() not in _ALLOWED_ENCODINGS:
            continue
        if (
            enc in ("cp949", "euc_kr")
            and "Hangul Syllables" in m.alphabets
            and "CJK Unified Ideographs" in m.alphabets
            and has_pure_cjk_candidate
        ):
            continue
        if enc in _LATIN_ENCODINGS and has_pure_cjk_candidate:
            continue
        if enc in _LATIN_ENCODINGS and getattr(m, "coherence", 0.0) < 0.1:
            continue
        return m
    return None


def payload_too_large_message(received: int, limit: int, *, exact: bool = True) -> str:
    shown = str(received) if exact else f"more than {received}"
    return f"upload exceeds size limit (received {shown} bytes, limit {limit} bytes)"


def _payload_too_large(received: int, limit: int, *, exact: bool = True) -> DomainError:
    return DomainError(
        ErrorType.PAYLOAD_TOO_LARGE,
        payload_too_large_message(received, limit, exact=exact),
    )


async def _read_body_limited(request: Request, max_bytes: int, limit: int) -> bytes:
    """Read the body, and stop once it passes ``max_bytes``.

    The abort message says "more than N bytes" because the remainder of the
    stream is not consumed and the exact size is unknown.
    """
    chunks: list[bytes] = []
    total = 0
    async for piece in request.stream():
        total += len(piece)
        if total > max_bytes:
            raise _payload_too_large(max_bytes, limit, exact=False)
        if piece:
            chunks.append(piece)
    return b"".join(chunks)


async def _read_form(request: Request, max_upload_bytes: int) -> FormData:
    """Parse a form without Starlette's 1 MiB in-memory field cap.

    File parts are spooled and sized in ``_read_upload_raw``. Non-file fields
    are buffered, so their cap is the configured limit plus one read chunk.
    That slack lets a field just over the limit reach ``_decode_source_text``,
    which reports the real byte count. A larger field is stopped by Starlette
    and mapped to the same 413 envelope.
    """
    part_limit = max_upload_bytes + _READ_CHUNK
    try:
        return await request.form(max_part_size=part_limit)
    except StarletteHTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else ""
        if exc.status_code == 400 and "exceeded maximum size" in detail:
            # Starlette stops the part at its cap and does not report the real
            # part size. Say the body was larger than that cap, not an exact count.
            raise _payload_too_large(part_limit, max_upload_bytes, exact=False) from exc
        raise


async def parse_create_job(request: Request, settings: Settings) -> CreateJobCommand:
    content_type = (request.headers.get("content-type") or "").lower()
    _assert_content_length(request, settings.max_upload_bytes)
    if content_type.startswith(_JSON_CONTENT):
        return await _parse_json(request, settings.max_upload_bytes)
    if content_type.startswith(_MULTIPART_CONTENT):
        return await _parse_multipart(request, settings.max_upload_bytes)
    raise DomainError(
        ErrorType.INVALID_INPUT,
        "content type must be application/json or multipart/form-data",
    )


def _assert_content_length(request: Request, max_upload_bytes: int) -> None:
    raw = request.headers.get("content-length")
    if raw is None:
        return
    try:
        length = int(raw)
    except ValueError:
        raise DomainError(ErrorType.INVALID_INPUT, "invalid content-length") from None
    if length > max_upload_bytes + _MULTIPART_OVERHEAD:
        raise _payload_too_large(length, max_upload_bytes)


async def _parse_json(request: Request, max_upload_bytes: int) -> CreateJobCommand:
    body = await _read_body_limited(
        request, max_upload_bytes + _MULTIPART_OVERHEAD, max_upload_bytes
    )
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise DomainError(ErrorType.INVALID_INPUT, "invalid JSON") from exc
    if not isinstance(payload, dict):
        raise DomainError(ErrorType.INVALID_INPUT, "JSON body must be an object")
    if "file" in payload:
        raise DomainError(ErrorType.INVALID_INPUT, "provide exactly one of text or file")
    try:
        parsed = CreateJobJsonBody.model_validate(payload)
    except ValidationError as exc:
        raise DomainError(ErrorType.INVALID_INPUT, validation_message(list(exc.errors()))) from exc
    text, _ = await _decode_source_text_async(_encode_text(parsed.text), max_upload_bytes)
    source_language = parsed.source_language.strip()
    target_language = parsed.target_language.strip()
    if parsed.mode in {JobMode.TRANSLATE, JobMode.SUBTITLE}:
        if not source_language:
            raise DomainError(ErrorType.INVALID_INPUT, "source_language is required")
        if not target_language:
            raise DomainError(ErrorType.INVALID_INPUT, "target_language is required")
    else:
        source_language = source_language or "auto"
        target_language = target_language or source_language

    return CreateJobCommand(
        source_language=source_language,
        target_language=target_language,
        text=text,
        voice=None if parsed.mode is JobMode.SUBTITLE else parsed.voice,
        speed=SPEED_DEFAULT if parsed.mode is JobMode.SUBTITLE else parsed.speed,
        output_format=(
            OutputFormat.MP3.value if parsed.mode is JobMode.SUBTITLE else parsed.output_format
        ),
        translation_profile_id=parsed.translation_profile_id,
        mode=parsed.mode,
        srt_timing=(SrtTiming.CONTINUOUS if parsed.mode is JobMode.SUBTITLE else parsed.srt_timing),
        normalize_text=False if parsed.mode is JobMode.SUBTITLE else parsed.normalize_text,
        tts_engine=None if parsed.mode is JobMode.SUBTITLE else parsed.tts_engine,
        document_format=parsed.document_format,
    )


async def _parse_multipart(request: Request, max_upload_bytes: int) -> CreateJobCommand:
    form = await _read_form(request, max_upload_bytes)
    text_value = form.get("text")
    upload = form.get("file")
    text_present = isinstance(text_value, str) and text_value.strip() != ""
    file_present = isinstance(upload, StarletteUploadFile) and bool(upload.filename)
    if text_present == file_present:
        raise DomainError(ErrorType.INVALID_INPUT, "provide exactly one of text or file")

    if file_present:
        assert isinstance(upload, StarletteUploadFile)
        text = await _read_upload(upload, max_upload_bytes)
    else:
        assert isinstance(text_value, str)
        text, _ = await _decode_source_text_async(_encode_text(text_value), max_upload_bytes)

    mode_raw = _optional_form_string(form.get("mode")) or JobMode.TRANSLATE.value
    try:
        mode = JobMode(mode_raw)
    except ValueError:
        raise DomainError(ErrorType.INVALID_INPUT, f"invalid mode: {mode_raw}") from None

    speed_raw = form.get("speed")
    output_raw = form.get("output_format")
    subtitle = mode is JobMode.SUBTITLE

    if subtitle:
        srt_timing = SrtTiming.CONTINUOUS
        speed = SPEED_DEFAULT
        output_format = OutputFormat.MP3.value
        normalize_text = False
        voice = None
        tts_engine = None
    else:
        timing_raw = _optional_form_string(form.get("srt_timing")) or SrtTiming.CONTINUOUS.value
        try:
            srt_timing = SrtTiming(timing_raw)
        except ValueError:
            raise DomainError(
                ErrorType.INVALID_INPUT, f"invalid srt_timing: {timing_raw[:32]}"
            ) from None
        speed = _parse_speed(speed_raw)
        output_format = _optional_form_string(output_raw) or OutputFormat.MP3.value
        normalize_text = _parse_bool(form.get("normalize_text"), "normalize_text")
        voice = _optional_form_string(form.get("voice"))
        tts_engine = _optional_form_string(form.get("tts_engine"))

    if mode == JobMode.NARRATE:
        source_language = _optional_form_string(form.get("source_language")) or "auto"
        target_language = _optional_form_string(form.get("target_language")) or source_language
    else:
        source_language = _form_string(form.get("source_language"), "source_language")
        target_language = _form_string(form.get("target_language"), "target_language")

    source_filename = None
    if file_present and isinstance(upload, StarletteUploadFile):
        source_filename = upload.filename
    return CreateJobCommand(
        source_language=source_language,
        target_language=target_language,
        text=text,
        voice=voice,
        speed=speed,
        output_format=output_format,
        translation_profile_id=_optional_form_string(form.get("translation_profile_id")),
        mode=mode,
        srt_timing=srt_timing,
        normalize_text=normalize_text,
        tts_engine=tts_engine,
        document_format=_optional_form_string(form.get("document_format")),
        source_filename=source_filename,
    )


async def _read_upload_raw(
    upload: UploadFile | StarletteUploadFile, max_upload_bytes: int
) -> bytes:
    _assert_safe_txt_filename(upload.filename)
    _assert_text_mime(upload.content_type)
    chunks: list[bytes] = []
    total = 0
    while True:
        piece = await upload.read(_READ_CHUNK)
        if not piece:
            break
        total += len(piece)
        if total > max_upload_bytes:
            raise _payload_too_large(total, max_upload_bytes)
        chunks.append(piece)
    return b"".join(chunks)


async def _read_upload(upload: UploadFile | StarletteUploadFile, max_upload_bytes: int) -> str:
    raw = await _read_upload_raw(upload, max_upload_bytes)
    text, _ = await _decode_source_text_async(raw, max_upload_bytes)
    return text


async def parse_detect_language(request: Request, max_upload_bytes: int) -> str:
    content_type = (request.headers.get("content-type") or "").lower()
    _assert_content_length(request, max_upload_bytes)
    if content_type.startswith(_JSON_CONTENT):
        body = await _read_body_limited(
            request, max_upload_bytes + _MULTIPART_OVERHEAD, max_upload_bytes
        )
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise DomainError(ErrorType.INVALID_INPUT, "invalid JSON") from exc
        if not isinstance(payload, dict):
            raise DomainError(ErrorType.INVALID_INPUT, "JSON body must be an object")
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            raise DomainError(ErrorType.INVALID_INPUT, "text is required")
        encoded = _encode_text(text)
        if len(encoded) > max_upload_bytes:
            raise _payload_too_large(len(encoded), max_upload_bytes)
        return text

    if content_type.startswith(_MULTIPART_CONTENT):
        form = await _read_form(request, max_upload_bytes)
        text_value = form.get("text")
        upload = form.get("file")
        text_present = isinstance(text_value, str) and text_value.strip() != ""
        file_present = isinstance(upload, StarletteUploadFile) and bool(upload.filename)
        if not text_present and not file_present:
            raise DomainError(ErrorType.INVALID_INPUT, "text is required")
        if text_present and file_present:
            raise DomainError(ErrorType.INVALID_INPUT, "provide exactly one of text or file")

        if file_present:
            assert isinstance(upload, StarletteUploadFile)
            raw = await _read_upload_raw(upload, max_upload_bytes)
            text, _ = await _decode_source_text_async(raw, max_upload_bytes)
        else:
            assert isinstance(text_value, str)
            text, _ = await _decode_source_text_async(_encode_text(text_value), max_upload_bytes)

        if not text.strip():
            raise DomainError(ErrorType.INVALID_INPUT, "text is required")
        return text

    # Otherwise treat as raw text
    body = await _read_body_limited(
        request, max_upload_bytes + _MULTIPART_OVERHEAD, max_upload_bytes
    )
    text, _ = await _decode_source_text_async(body, max_upload_bytes)
    if not text.strip():
        raise DomainError(ErrorType.INVALID_INPUT, "text is required")
    return text


async def parse_analyze(request: Request, settings: Settings) -> tuple[str, str]:
    content_type = (request.headers.get("content-type") or "").lower()
    _assert_content_length(request, settings.max_upload_bytes)
    if content_type.startswith(_JSON_CONTENT):
        body = await _read_body_limited(
            request, settings.max_upload_bytes + _MULTIPART_OVERHEAD, settings.max_upload_bytes
        )
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise DomainError(ErrorType.INVALID_INPUT, "invalid JSON") from exc
        if not isinstance(payload, dict):
            raise DomainError(ErrorType.INVALID_INPUT, "JSON body must be an object")
        text_val = payload.get("text")
        if not isinstance(text_val, str) or not text_val.strip():
            raise DomainError(ErrorType.INVALID_INPUT, "text is required")
        text, encoding = await _decode_source_text_async(
            _encode_text(text_val), settings.max_upload_bytes
        )
        if not text.strip():
            raise DomainError(ErrorType.INVALID_INPUT, "text is required")
        return text, encoding

    if content_type.startswith(_MULTIPART_CONTENT):
        form = await _read_form(request, settings.max_upload_bytes)
        text_value = form.get("text")
        upload = form.get("file")
        text_present = isinstance(text_value, str) and text_value.strip() != ""
        file_present = isinstance(upload, StarletteUploadFile) and bool(upload.filename)
        if not text_present and not file_present:
            raise DomainError(ErrorType.INVALID_INPUT, "text is required")
        if text_present and file_present:
            raise DomainError(ErrorType.INVALID_INPUT, "provide exactly one of text or file")

        if file_present:
            assert isinstance(upload, StarletteUploadFile)
            raw = await _read_upload_raw(upload, settings.max_upload_bytes)
            text, encoding = await _decode_source_text_async(raw, settings.max_upload_bytes)
        else:
            assert isinstance(text_value, str)
            text, encoding = await _decode_source_text_async(
                _encode_text(text_value), settings.max_upload_bytes
            )

        if not text.strip():
            raise DomainError(ErrorType.INVALID_INPUT, "text is required")
        return text, encoding

    raise DomainError(
        ErrorType.INVALID_INPUT,
        "content type must be application/json or multipart/form-data",
    )


def _encode_text(text: str) -> bytes:
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as exc:
        # JSON may carry half of an emoji, which is not valid text.
        raise DomainError(
            ErrorType.INVALID_INPUT,
            f"text has a broken character at position {exc.start + 1}",
        ) from exc


async def _decode_source_text_async(
    raw: bytes, max_upload_bytes: int | None = None
) -> tuple[str, str]:
    # charset_normalizer and the decode of a full novel are CPU work. Keep them
    # off the event loop so /health and other requests stay responsive.
    return await run_in_threadpool(_decode_source_text, raw, max_upload_bytes)


def _decode_source_text(raw: bytes, max_upload_bytes: int | None = None) -> tuple[str, str]:
    if max_upload_bytes is not None and len(raw) > max_upload_bytes:
        raise _payload_too_large(len(raw), max_upload_bytes)

    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            text = raw[3:].decode("utf-8")
            encoding = "utf-8-sig"
        except UnicodeDecodeError as exc:
            raise DomainError(
                ErrorType.INVALID_INPUT, "source text has unsupported encoding"
            ) from exc
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = raw.decode("utf-16")
            encoding = "utf-16"
        except UnicodeDecodeError as exc:
            raise DomainError(
                ErrorType.INVALID_INPUT, "source text has unsupported encoding"
            ) from exc
    else:
        try:
            text = raw.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError as decode_error:
            matches = charset_normalizer.from_bytes(raw)
            selected_match = _select_charset_match(matches)
            if selected_match is None:
                raise DomainError(
                    ErrorType.INVALID_INPUT,
                    "source text has unsupported encoding: byte "
                    f"{decode_error.start + 1} is not valid UTF-8; save the file as UTF-8",
                ) from decode_error
            try:
                text = str(selected_match)
                encoding = selected_match.encoding
            except Exception as exc:
                raise DomainError(
                    ErrorType.INVALID_INPUT, "source text has unsupported encoding"
                ) from exc

    if "\x00" in text:
        raise DomainError(ErrorType.INVALID_INPUT, "source text must not contain null bytes")
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n"), encoding


def _assert_safe_txt_filename(filename: str | None) -> None:
    if filename is None or not filename.strip():
        raise DomainError(ErrorType.INVALID_INPUT, "filename is required")
    if "\x00" in filename:
        raise DomainError(ErrorType.INVALID_INPUT, "filename must not contain null bytes")
    normalized = filename.replace("\\", "/")
    if ".." in normalized.split("/"):
        raise DomainError(ErrorType.INVALID_INPUT, "filename must not contain path traversal")
    name = Path(filename).name
    if name in {".", ".."} or not name.lower().endswith((".txt", ".srt", ".vtt", ".ass")):
        raise DomainError(
            ErrorType.INVALID_INPUT, "file must be a .txt, .srt, .vtt, or .ass document"
        )


def _assert_text_mime(content_type: str | None) -> None:
    if not content_type:
        return
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in _ALLOWED_FILE_MIME or mime.startswith("text/"):
        return
    raise DomainError(ErrorType.INVALID_INPUT, "file MIME type must be text")


def _form_string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DomainError(ErrorType.INVALID_INPUT, f"{field} is required")
    return value


def _optional_form_string(value: object) -> str | None:
    if value is None or isinstance(value, StarletteUploadFile):
        return None
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _parse_bool(value: object, field: str) -> bool:
    raw = (_optional_form_string(value) or "false").lower()
    if raw in {"true", "1"}:
        return True
    if raw in {"false", "0"}:
        return False
    raise DomainError(ErrorType.INVALID_INPUT, f"{field} must be true or false")


def _parse_speed(value: object) -> float:
    if value is None or value == "":
        return SPEED_DEFAULT
    if isinstance(value, StarletteUploadFile):
        raise DomainError(ErrorType.INVALID_INPUT, "speed must be a number")
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise DomainError(ErrorType.INVALID_INPUT, "speed must be a number") from exc
