import logging
from time import perf_counter
from typing import Any
from uuid import UUID, uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as DatabaseTimeoutError
from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from devpilot.logging import request_id_context

logger = logging.getLogger(__name__)


class ErrorDetail(BaseModel):
    code: str
    message: str
    request_id: UUID
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(BaseModel):
    error: ErrorDetail


class AppError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        self.details = details or {}


def error_response(request: Request, error: AppError) -> JSONResponse:
    request_id = getattr(request.state, "request_id", str(uuid4()))
    body = ErrorResponse(
        error=ErrorDetail(
            code=error.code,
            message=error.message,
            request_id=UUID(request_id),
            retryable=error.retryable,
            details=error.details,
        )
    )
    headers = {"X-Request-ID": request_id, "Cache-Control": "no-store"}
    if error.status_code == 429 and isinstance(error.details.get("retry_after"), int):
        headers["Retry-After"] = str(error.details["retry_after"])
    return JSONResponse(
        body.model_dump(mode="json"),
        status_code=error.status_code,
        headers=headers,
    )


def install_error_handlers(app: FastAPI) -> None:
    async def database_unavailable(request: Request, exc: Exception) -> JSONResponse:
        logger.warning("database_unavailable", extra={"error_code": "DATABASE_UNAVAILABLE"})
        return error_response(
            request,
            AppError(
                "DATABASE_UNAVAILABLE",
                "数据服务暂不可用，请稍后重试。",
                status_code=503,
                retryable=True,
            ),
        )

    async def app_error(request: Request, exc: AppError) -> JSONResponse:
        return error_response(request, exc)

    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        codes = {
            401: "AUTH_REQUIRED",
            403: "PERMISSION_DENIED",
            404: "RESOURCE_NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
            413: "UPLOAD_TOO_LARGE",
            429: "RATE_LIMITED",
        }
        response = error_response(
            request,
            AppError(
                codes.get(exc.status_code, "HTTP_ERROR"),
                "请求无法完成。",
                status_code=exc.status_code,
                retryable=exc.status_code in {429, 502, 503, 504},
            ),
        )
        if exc.headers:
            response.headers.update(exc.headers)
        return response

    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return error_response(
            request,
            AppError(
                "VALIDATION_ERROR",
                "请求参数校验失败。",
                status_code=422,
                details={
                    "errors": [
                        {"loc": list(item["loc"]), "type": item["type"]} for item in exc.errors()
                    ]
                },
            ),
        )

    async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.error(
            "request_failed",
            exc_info=exc,
            extra={
                "request_id": getattr(request.state, "request_id", None),
                "error_code": "INTERNAL_ERROR",
            },
        )
        return error_response(
            request,
            AppError(
                "INTERNAL_ERROR",
                "服务内部错误。",
                status_code=500,
            ),
        )

    app.add_exception_handler(AppError, app_error)  # type: ignore[arg-type]
    app.add_exception_handler(HTTPException, http_error)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_error)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, unexpected_error)
    app.add_exception_handler(OperationalError, database_unavailable)
    app.add_exception_handler(DatabaseTimeoutError, database_unavailable)


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = dict(scope["headers"]).get(b"x-request-id", b"").decode("latin-1")
        try:
            request_id = str(UUID(incoming))
        except ValueError:
            request_id = str(uuid4())
        scope.setdefault("state", {})["request_id"] = request_id
        token = request_id_context.set(request_id)
        started = perf_counter()
        status = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [(k, v) for k, v in message.get("headers", []) if k != b"x-request-id"]
                message["headers"] = [*headers, (b"x-request-id", request_id.encode("ascii"))]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            logger.info(
                "http_request",
                extra={
                    "method": scope["method"],
                    "path": scope["path"],
                    "status_code": status,
                    "duration_ms": round((perf_counter() - started) * 1000, 2),
                },
            )
            request_id_context.reset(token)
