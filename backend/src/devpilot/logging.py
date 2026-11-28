import json
import logging
import re
import traceback
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

request_id_context: ContextVar[str | None] = ContextVar("request_id", default=None)
_SENSITIVE = re.compile(
    r"password|secret|token|authorization|cookie|api.?key|database_url|redis_url", re.I
)
_URL_CREDENTIAL = re.compile(r"(\w+://)[^\s/@]+(?::[^\s/@]*)?@")
_BEARER = re.compile(r"Bearer\s+[^\s,;\"']+", re.I)


class JsonFormatter(logging.Formatter):
    def __init__(self, secrets: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.secrets = tuple(value for value in secrets if value)

    def redact(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {
                str(key): "[REDACTED]" if _SENSITIVE.search(str(key)) else self.redact(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.redact(item) for item in value]
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[REDACTED]")
            value = _URL_CREDENTIAL.sub(r"\1[REDACTED]@", value)
            return _BEARER.sub("Bearer [REDACTED]", value)
        return value

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "service": "devpilot",
            "request_id": getattr(record, "request_id", request_id_context.get()),
            "event": record.getMessage(),
        }
        for name in (
            "run_id",
            "job_id",
            "space_id",
            "duration_ms",
            "error_code",
            "method",
            "path",
            "status_code",
            "fields",
        ):
            if hasattr(record, name):
                payload[name] = getattr(record, name)
        if record.exc_info and record.exc_info[0]:
            payload["exception_type"] = record.exc_info[0].__name__
            payload["traceback"] = [
                {"file": frame.filename, "line": frame.lineno, "function": frame.name}
                for frame in traceback.extract_tb(record.exc_info[2])
            ]
        return json.dumps(self.redact(payload), ensure_ascii=False, default=str)


def configure_logging(level: str, secrets: tuple[str, ...]) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(secrets))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        framework_logger = logging.getLogger(name)
        framework_logger.disabled = False
        framework_logger.handlers.clear()
        framework_logger.propagate = True
