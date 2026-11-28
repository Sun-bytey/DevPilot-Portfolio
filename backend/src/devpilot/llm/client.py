import asyncio
import json
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextvars import ContextVar
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from time import perf_counter
from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from devpilot.config import Settings
from devpilot.errors import AppError
from devpilot.llm.schemas import ChatMessage, ChatResult, StreamEvent, ToolCall, ToolDefinition
from devpilot.llm.usage import Attempt, Usage

_RETRYABLE = {429, 502, 503, 504}
attempt_observer: ContextVar[Callable[[list[Attempt]], Awaitable[None]] | None] = ContextVar(
    "model_attempt_observer", default=None
)


class ModelError(AppError):
    def __init__(
        self,
        reason: str,
        *,
        retryable: bool = False,
        attempts: list[Attempt] | None = None,
        schema: bool = False,
        issues: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(
            "MODEL_SCHEMA_INVALID" if schema else "MODEL_UNAVAILABLE",
            "模型返回的数据不符合契约。" if schema else "模型服务暂不可用。",
            status_code=502 if schema else 503,
            retryable=retryable,
            details={
                "reason": reason,
                "attempt_count": len(attempts or []),
                **({"issues": issues} if issues else {}),
            },
        )
        self.attempts = attempts or []


def parse_usage(payload: Any) -> Usage:
    if payload is None:
        return Usage()
    if not isinstance(payload, dict):
        raise ValueError("invalid usage")
    return Usage(
        input_tokens=payload.get("prompt_tokens"),
        output_tokens=payload.get("completion_tokens"),
        total_tokens=payload.get("total_tokens"),
        cached_input_tokens=payload.get(
            "prompt_cache_hit_tokens",
            (payload.get("prompt_tokens_details") or {}).get("cached_tokens"),
        ),
        reasoning_tokens=(payload.get("completion_tokens_details") or {}).get("reasoning_tokens"),
    )


def validation_issues(model: type[BaseModel], error: ValidationError) -> list[dict[str, Any]]:
    schema = model.model_json_schema()
    issues = []
    for problem in error.errors(include_input=False, include_context=False, include_url=False)[:6]:
        location: list[str | int] = []
        field = schema
        for part in problem["loc"]:
            if "$ref" in field:
                field = schema.get("$defs", {}).get(field["$ref"].removeprefix("#/$defs/"), {})
            child = (
                field.get("items")
                if isinstance(part, int)
                else field.get("properties", {}).get(part)
            )
            if not isinstance(child, dict):
                break
            location.append(part)
            field = child
        issues.append({"location": location, "type": problem["type"]})
    return issues


class ChatClient:
    """OpenAI-compatible wire format; only project-owned types cross this boundary."""

    def __init__(self, settings: Settings, *, http_client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self._owned = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(settings.llm_timeout_seconds, connect=5),
            follow_redirects=False,
        )
        self._slots = asyncio.Semaphore(settings.llm_max_concurrency)

    async def aclose(self) -> None:
        if self._owned:
            await self._http.aclose()

    def _payload(
        self,
        messages: Sequence[ChatMessage],
        tools: Sequence[ToolDefinition],
        response_model: type[BaseModel] | None,
        max_tokens: int,
        tool_choice: str,
    ) -> dict[str, Any]:
        config = self.settings
        if not all(
            (
                config.llm_provider,
                config.llm_base_url,
                config.llm_model,
                config.llm_api_key.get_secret_value(),
            )
        ):
            raise ModelError("not_configured")
        if not messages or not 1 <= max_tokens <= 8192:
            raise ValueError("messages required; max_tokens must be between 1 and 8192")
        wire_messages: list[dict[str, Any]] = []
        for message in messages:
            item = message.model_dump(exclude_none=True, exclude={"tool_calls"})
            if message.role == "tool" and not message.tool_call_id:
                raise ValueError("tool messages require tool_call_id")
            if message.tool_calls:
                item["content"] = message.content
                item["tool_calls"] = [
                    {
                        "id": tool.id,
                        "type": "function",
                        "function": {
                            "name": tool.name,
                            "arguments": json.dumps(tool.arguments, ensure_ascii=False),
                        },
                    }
                    for tool in message.tool_calls
                ]
            wire_messages.append(item)
        payload: dict[str, Any] = {
            "model": config.llm_model,
            "messages": wire_messages,
            "max_tokens": max_tokens,
        }
        if config.llm_provider == "deepseek":
            # S01 uses non-thinking mode to bound probe output and permit forced tool choice.
            payload["thinking"] = {"type": "disabled"}
        if tools:
            if tool_choice not in {"auto", "required", "none"}:
                raise ValueError("invalid tool_choice")
            payload["tools"] = [
                {"type": "function", "function": tool.model_dump()} for tool in tools
            ]
            payload["tool_choice"] = tool_choice
        if response_model is not None:
            schema = response_model.model_json_schema()
            payload["messages"] = [
                {
                    "role": "system",
                    "content": "Return only a JSON object matching this JSON schema: "
                    + json.dumps(schema),
                },
                *wire_messages,
            ]
            payload["response_format"] = (
                {"type": "json_object"}
                if config.llm_provider == "deepseek"
                else {
                    "type": "json_schema",
                    "json_schema": {
                        "name": response_model.__name__,
                        "strict": True,
                        "schema": schema,
                    },
                }
            )
        return payload

    async def _open(
        self, payload: dict[str, Any], *, stream: bool = False, max_retries: int | None = None
    ) -> tuple[httpx.Response, list[Attempt]]:
        attempts: list[Attempt] = []
        retries = self.settings.llm_max_retries if max_retries is None else max_retries
        for index in range(retries + 1):
            attempt = Attempt(number=index + 1)
            attempts.append(attempt)
            started = perf_counter()
            response: httpx.Response | None = None
            retry_after: float | None = None
            observer = attempt_observer.get()
            if observer:
                await observer(attempts)
            try:
                request = self._http.build_request(
                    "POST",
                    self.settings.llm_base_url + "/chat/completions",
                    json=payload,
                    headers={
                        "Authorization": "Bearer " + self.settings.llm_api_key.get_secret_value(),
                        "Accept": "text/event-stream" if stream else "application/json",
                    },
                )
                response = await self._http.send(request, stream=stream)
                attempt.status_code = response.status_code
                attempt.provider_request_id = response.headers.get("x-request-id")
                if 200 <= response.status_code < 300:
                    return response, attempts
                attempt.outcome = "http_error"
                retryable = response.status_code in _RETRYABLE
                if "retry-after" in response.headers:
                    raw = response.headers["retry-after"]
                    try:
                        retry_after = max(0, float(raw))
                    except ValueError:
                        try:
                            retry_after = max(
                                0, (parsedate_to_datetime(raw) - datetime.now(UTC)).total_seconds()
                            )
                        except (ValueError, TypeError, OverflowError):
                            retry_after = None
                reason = "authentication" if response.status_code in {401, 403} else "http_error"
            except httpx.DecodingError:
                attempt.outcome = "schema_error"
                raise ModelError("invalid_encoding", schema=True, attempts=attempts) from None
            except httpx.TransportError:
                attempt.outcome = "transport_error"
                retryable, reason = True, "transport_error"
            except asyncio.CancelledError:
                attempt.outcome = "cancelled"
                raise
            finally:
                attempt.duration_ms = round((perf_counter() - started) * 1000, 2)
                if response is not None and not 200 <= response.status_code < 300:
                    await response.aclose()
                if observer:
                    await observer(attempts)
            if not retryable or index == retries or (retry_after is not None and retry_after > 30):
                raise ModelError(reason, retryable=retryable, attempts=attempts) from None
            delay = retry_after if retry_after is not None else min(8, 0.5 * 2**index)
            await asyncio.sleep(delay + random.uniform(0, 0.1))
        raise AssertionError("unreachable")

    def _result(
        self,
        message: dict[str, Any],
        finish_reason: str,
        attempts: list[Attempt],
        usage: Usage,
        response_model: type[BaseModel] | None = None,
    ) -> ChatResult:
        if response_model is not None and finish_reason == "length":
            raise ModelError("truncated_response", schema=True, attempts=attempts)
        if finish_reason not in {"stop", "tool_calls"} or message.get("refusal"):
            raise ValueError("incomplete or refused response")
        calls = [
            ToolCall(
                id=call["id"],
                name=call["function"]["name"],
                arguments=json.loads(call["function"]["arguments"]),
            )
            for call in message.get("tool_calls", [])
        ]
        content = message.get("content")
        if not content and not calls:
            raise ValueError("empty response")
        structured = None
        if response_model is not None:
            if not isinstance(content, str):
                raise ValueError("structured response requires text")
            try:
                structured = response_model.model_validate_json(content, strict=True).model_dump(
                    mode="json"
                )
            except ValidationError as error:
                raise ModelError(
                    "invalid_structured_output",
                    schema=True,
                    attempts=attempts,
                    issues=validation_issues(response_model, error),
                ) from None
        attempts[-1].outcome = "success"
        attempts[-1].usage = usage
        return ChatResult(
            content=content,
            tool_calls=calls,
            structured=structured,
            reasoning_content=message.get("reasoning_content"),
            finish_reason=finish_reason,
            usage=usage,
            attempts=attempts,
            provider_request_id=attempts[-1].provider_request_id,
        )

    def request_token_bound(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        response_model: type[BaseModel] | None = None,
        max_tokens: int = 2000,
    ) -> int:
        payload = self._payload(messages, tools, response_model, max_tokens, "auto")
        return len(json.dumps(payload, ensure_ascii=False).encode()) + 512 + max_tokens

    async def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        response_model: type[BaseModel] | None = None,
        max_tokens: int = 256,
        tool_choice: str = "auto",
        max_retries: int | None = None,
    ) -> ChatResult:
        payload = self._payload(messages, tools, response_model, max_tokens, tool_choice)
        async with self._slots:
            response, attempts = await self._open(payload, max_retries=max_retries)
            started = perf_counter()
            try:
                body = response.json()
                usage = parse_usage(body.get("usage"))
                attempts[-1].usage = usage
                choice = body["choices"][0]
                return self._result(
                    choice["message"], choice["finish_reason"], attempts, usage, response_model
                )
            except ModelError:
                attempts[-1].outcome = "schema_error"
                raise
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                attempts[-1].outcome = "schema_error"
                raise ModelError("invalid_response", schema=True, attempts=attempts) from None
            finally:
                attempts[-1].duration_ms += round((perf_counter() - started) * 1000, 2)
                await response.aclose()

    async def stream(
        self,
        messages: Sequence[ChatMessage],
        *,
        tools: Sequence[ToolDefinition] = (),
        max_tokens: int = 256,
    ) -> AsyncIterator[StreamEvent]:
        payload = self._payload(messages, tools, None, max_tokens, "auto")
        payload.update(stream=True, stream_options={"include_usage": True})
        async with self._slots:
            response, attempts = await self._open(payload, stream=True)
            started = perf_counter()
            try:
                async for event in self._events(response, attempts):
                    yield event
            except (TimeoutError, httpx.TransportError):
                attempts[-1].outcome = "stream_error"
                # Replaying after any streamed output could duplicate user-visible content.
                raise ModelError("stream_interrupted", retryable=False, attempts=attempts) from None
            except (
                ValueError,
                KeyError,
                IndexError,
                TypeError,
                AttributeError,
                httpx.DecodingError,
            ):
                attempts[-1].outcome = "schema_error"
                raise ModelError("invalid_stream", schema=True, attempts=attempts) from None
            except (GeneratorExit, asyncio.CancelledError):
                attempts[-1].outcome = "cancelled"
                raise
            finally:
                attempts[-1].duration_ms += round((perf_counter() - started) * 1000, 2)
                await response.aclose()

    async def _events(
        self, response: httpx.Response, attempts: list[Attempt]
    ) -> AsyncIterator[StreamEvent]:
        if "text/event-stream" not in response.headers.get("content-type", ""):
            raise ValueError("not SSE")
        content, reasoning = "", ""
        calls: dict[int, dict[str, Any]] = {}
        finish_reason: str | None = None
        usage = Usage()
        data_lines: list[str] = []
        async for line in response.aiter_lines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
                continue
            if line or not data_lines:
                continue
            raw = "\n".join(data_lines)
            data_lines.clear()
            if raw == "[DONE]":
                if finish_reason is None:
                    raise ValueError("missing finish reason")
                message = {
                    "content": content or None,
                    "reasoning_content": reasoning or None,
                    "tool_calls": [calls[index] for index in sorted(calls)],
                }
                result = self._result(message, finish_reason, attempts, usage)
                yield StreamEvent(kind="done", result=result)
                return
            body = json.loads(raw)
            if body.get("error"):
                attempts[-1].outcome = "stream_error"
                raise ModelError("stream_provider_error", attempts=attempts)
            if body.get("usage") is not None:
                usage = parse_usage(body["usage"])
                attempts[-1].usage = usage
            for choice in body["choices"]:
                if choice.get("index", 0) != 0:
                    raise ValueError("multiple choices unsupported")
                if choice.get("finish_reason"):
                    finish_reason = choice["finish_reason"]
                delta = choice["delta"]
                if delta.get("refusal"):
                    raise ValueError("refused")
                for field, kind in (("content", "text"), ("reasoning_content", "reasoning")):
                    if delta.get(field):
                        value = delta[field]
                        if not isinstance(value, str):
                            raise ValueError("invalid text delta")
                        if field == "content":
                            content += value
                        else:
                            reasoning += value
                        yield StreamEvent(kind=kind, text=value)  # type: ignore[arg-type]
                for call in delta.get("tool_calls", []):
                    index = call["index"]
                    current = calls.setdefault(
                        index, {"id": "", "function": {"name": "", "arguments": ""}}
                    )
                    if call.get("id"):
                        current["id"] = call["id"]
                    function = call.get("function", {})
                    for field in ("name", "arguments"):
                        current["function"][field] += function.get(field, "")
                    yield StreamEvent(
                        kind="tool_call_delta",
                        tool_index=index,
                        tool_call_id=call.get("id"),
                        tool_name=function.get("name"),
                        arguments_delta=function.get("arguments"),
                    )
        attempts[-1].outcome = "stream_error"
        raise ModelError("stream_missing_done", attempts=attempts)
