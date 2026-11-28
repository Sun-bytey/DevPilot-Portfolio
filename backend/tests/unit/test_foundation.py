import json
import logging
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from devpilot.config import Settings
from devpilot.errors import AppError, ErrorResponse
from devpilot.logging import JsonFormatter, configure_logging, request_id_context
from devpilot.main import create_app


@pytest.fixture
def settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    return Settings(
        _env_file=None,
        database_url="postgresql+psycopg://user:secret@localhost/test",
        redis_url="redis://localhost:6379/0",
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("database_url", "sqlite:///tmp.db"),
        ("database_url", "postgresql+psycopg://host"),
        ("redis_url", "https://host/0"),
        ("redis_url", "redis://host/not-a-db"),
        ("redis_url", "redis://host:70000/0"),
        ("app_env", "prodution"),
        ("llm_base_url", "http://remote.example/v1"),
        ("llm_base_url", "https://user:private@api.example/v1"),
        ("llm_base_url", "https://api.example/v1?api_key=private"),
        ("embedding_dim", 0),
    ],
)
def test_invalid_configuration(settings: Settings, field: str, value: str | int) -> None:
    values = settings.model_dump()
    values[field] = value
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None, **values)
    assert "input_value" not in str(caught.value)
    if isinstance(value, str):
        assert value not in str(caught.value)


def test_missing_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    with pytest.raises(ValidationError) as caught:
        Settings(_env_file=None)
    assert {item["loc"][0] for item in caught.value.errors()} == {"database_url", "redis_url"}


def test_redaction_and_safe_exception() -> None:
    formatter = JsonFormatter(("local-api-secret",))
    record = logging.LogRecord(
        "test",
        logging.ERROR,
        __file__,
        1,
        "failed postgresql://u:password@host/db Bearer abc local-api-secret",
        (),
        None,
    )
    record.fields = {"cookie": "session-private", "nested": {"api_key": "hidden"}}
    try:
        raise RuntimeError("untrusted-document-content")
    except RuntimeError as exc:
        record.exc_info = (type(exc), exc, exc.__traceback__)
    payload = formatter.format(record)
    for secret in ["password", "Bearer abc", "local-api-secret", "session-private", "hidden"]:
        assert secret not in payload
    assert json.loads(payload)["exception_type"] == "RuntimeError"
    # Source lines can contain literals; the exception message itself is never serialized.
    assert "RuntimeError: untrusted-document-content" not in payload


def test_uvicorn_exception_log_uses_redaction(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", ("test-private-key",))
    try:
        raise RuntimeError("private-document-content test-private-key")
    except RuntimeError:
        logging.getLogger("uvicorn.error").exception("ASGI failure test-private-key")
    output = capsys.readouterr().err
    assert "test-private-key" not in output
    assert "private-document-content" not in output
    payload = json.loads(output)
    assert payload["exception_type"] == "RuntimeError"
    assert payload["event"] == "ASGI failure [REDACTED]"


async def test_request_ids_errors_and_no_secret_echo(settings: Settings) -> None:
    app = create_app(settings)

    class Input(BaseModel):
        count: int

    @app.post("/__test/input")
    async def parse_input(body: Input) -> Input:
        return body

    @app.get("/__test/conflict")
    async def conflict() -> None:
        raise AppError(
            "REVISION_CONFLICT", "版本冲突。", status_code=409, details={"current_revision": 3}
        )

    @app.get("/__test/unexpected")
    async def unexpected() -> None:
        raise RuntimeError("private-api-secret")

    # No lifespan/network is needed to verify the HTTP error contract.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        correlation = str(uuid4())
        response = await client.get("/api/v1/health/live", headers={"X-Request-ID": correlation})
        assert response.status_code == 200
        assert response.headers["X-Request-ID"] == correlation
        for path, status, code in [
            ("/missing", 404, "RESOURCE_NOT_FOUND"),
            ("/__test/conflict", 409, "REVISION_CONFLICT"),
            ("/__test/unexpected", 500, "INTERNAL_ERROR"),
        ]:
            response = await client.get(path, headers={"X-Request-ID": "bad\tvalue"})
            assert response.status_code == status
            error = ErrorResponse.model_validate(response.json()).error
            assert error.code == code
            assert str(error.request_id) == response.headers["X-Request-ID"]
            UUID(response.headers["X-Request-ID"])
            assert "private-api-secret" not in response.text
        response = await client.post("/__test/input", json={"count": "private-api-secret"})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"
        assert "private-api-secret" not in response.text
    assert request_id_context.get() is None


def test_openapi_does_not_need_runtime_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    schema = create_app().openapi()
    assert (
        schema["components"]["schemas"]["ErrorDetail"]["properties"]["request_id"]["format"]
        == "uuid"
    )
