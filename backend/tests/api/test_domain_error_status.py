"""The HTTP status follows the kind of error, never its wording."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.domain.errors import ConflictError, DomainError, ErrorType, NotFoundError
from app.main import create_app


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (NotFoundError("any wording"), 404),
        (ConflictError("any wording"), 409),
        (DomainError(ErrorType.INVALID_INPUT, "job not found"), 400),
        (DomainError(ErrorType.STORAGE_FAILED, "any wording"), 503),
    ],
)
def test_status_follows_the_error_class(error: DomainError, status: int) -> None:
    app: FastAPI = create_app()

    @app.get("/raise")
    async def _raise() -> None:
        raise error

    response = TestClient(app).get("/raise")
    assert response.status_code == status
    assert response.json() == {"error_type": error.error_type.value, "message": error.message}
