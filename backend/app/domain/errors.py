from enum import StrEnum


class ErrorType(StrEnum):
    INVALID_INPUT = "INVALID_INPUT"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    UNSUPPORTED_LANGUAGE = "UNSUPPORTED_LANGUAGE"
    TRANSLATION_FAILED = "TRANSLATION_FAILED"
    TTS_FAILED = "TTS_FAILED"
    AUDIO_PROCESSING_FAILED = "AUDIO_PROCESSING_FAILED"
    STORAGE_FAILED = "STORAGE_FAILED"
    PROVIDER_RATE_LIMIT = "PROVIDER_RATE_LIMIT"
    TIMEOUT = "TIMEOUT"
    WORKER_FAILED = "WORKER_FAILED"
    PROVIDER_CONFIGURATION_ERROR = "PROVIDER_CONFIGURATION_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class DomainError(Exception):
    """User-facing domain failure with a stable error_type code."""

    def __init__(
        self,
        error_type: ErrorType,
        message: str,
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.retry_after_seconds = retry_after_seconds


class NotFoundError(DomainError):
    """The job or chapter does not exist."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorType.INVALID_INPUT, message)


class ConflictError(DomainError):
    """The request is valid, but not in the current state of the job."""

    def __init__(self, message: str) -> None:
        super().__init__(ErrorType.INVALID_INPUT, message)
