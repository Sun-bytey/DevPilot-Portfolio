import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, SecretStr

from devpilot.config import Settings
from devpilot.llm.client import ChatClient, ModelError
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.schemas import ChatMessage, ToolDefinition


class ProbeOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    answer: str
    count: int


@pytest.fixture
def model_settings() -> Settings:
    return Settings(
        _env_file=None,
        database_url="postgresql+psycopg://u:p@localhost/test",
        redis_url="redis://localhost/0",
        llm_provider="deepseek",
        llm_base_url="https://model.test",
        llm_model="test-model",
        llm_api_key=SecretStr("test-private-key"),
        embedding_provider="fastembed",
        embedding_model="BAAI/bge-small-zh-v1.5",
        embedding_dim=512,
        embedding_profile="bge-small-zh-v1.5-512-test",
    )


def completion(content: Any = "中文正常", **kwargs: Any) -> dict[str, Any]:
    return {
        "choices": [{"message": {"content": content, **kwargs}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
    }


async def test_chinese_tool_calls_and_structured_output(model_settings: Settings) -> None:
    bodies = [
        completion(),
        completion(
            None,
            tool_calls=[
                {"id": "call_1", "function": {"name": "lookup", "arguments": '{"query":"数据库"}'}}
            ],
        ),
        completion('{"answer":"成功","count":1}'),
    ]
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        assert request.headers["authorization"] == "Bearer test-private-key"
        return httpx.Response(200, json=bodies[len(requests) - 1], headers={"x-request-id": "p-1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ChatClient(model_settings, http_client=http)
        messages = [ChatMessage(role="user", content="你好")]
        result = await client.complete(messages)
        assert result.content == "中文正常"
        assert result.usage.total_tokens == 13
        assert result.provider_request_id == "p-1"
        assert result.attempts[0].cost is None
        tool = ToolDefinition(name="lookup", description="查询", parameters={"type": "object"})
        result = await client.complete(messages, tools=[tool], tool_choice="required")
        assert result.tool_calls[0].arguments == {"query": "数据库"}
        result = await client.complete(messages, response_model=ProbeOutput)
        assert result.structured == {"answer": "成功", "count": 1}
        assert requests[2]["response_format"] == {"type": "json_object"}
        assert requests[0]["thinking"] == {"type": "disabled"}
        await client.aclose()
        assert not http.is_closed


@pytest.mark.parametrize("status,expected", [(401, 1), (403, 1), (400, 1), (429, 3), (503, 3)])
async def test_retry_policy_and_no_provider_error_echo(
    model_settings: Settings, monkeypatch: pytest.MonkeyPatch, status: int, expected: int
) -> None:
    sleeps = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("devpilot.llm.client.asyncio.sleep", sleep)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(status, text="test-private-key", headers={"retry-after": "2"})
        )
    ) as http:
        with pytest.raises(ModelError) as caught:
            await ChatClient(model_settings, http_client=http).complete(
                [ChatMessage(role="user", content="测试")]
            )
    assert len(caught.value.attempts) == expected
    assert len(sleeps) == expected - 1
    assert all(delay >= 2 for delay in sleeps)
    assert "test-private-key" not in str(caught.value)
    assert all(item.usage.total_tokens is None for item in caught.value.attempts)


async def test_timeout_then_success_and_missing_usage(
    model_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def sleep(_: float) -> None:
        return None

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadTimeout("key-in-provider-exception", request=request)
        body = completion()
        body.pop("usage")
        return httpx.Response(200, json=body)

    monkeypatch.setattr("devpilot.llm.client.asyncio.sleep", sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await ChatClient(model_settings, http_client=http).complete(
            [ChatMessage(role="user", content="测试")]
        )
    assert len(result.attempts) == 2
    assert result.attempts[0].outcome == "transport_error"
    assert result.usage.total_tokens is None
    assert all(item.cost is None for item in result.attempts)


@pytest.mark.parametrize(
    "body,reason",
    [
        (completion("not JSON"), "invalid_structured_output"),
        (completion('{"answer":"ok","count":"1"}'), "invalid_structured_output"),
        (completion('{"answer":"ok"}'), "invalid_structured_output"),
        ({"choices": []}, "invalid_response"),
        ({"choices": "bad"}, "invalid_response"),
        (completion(None), "invalid_response"),
        (
            {"choices": [{"message": {"content": "partial"}, "finish_reason": "length"}]},
            "truncated_response",
        ),
    ],
)
async def test_invalid_output_is_not_retried(
    model_settings: Settings, body: dict[str, Any], reason: str
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    ) as http:
        with pytest.raises(ModelError) as caught:
            await ChatClient(model_settings, http_client=http).complete(
                [ChatMessage(role="user", content="JSON")], response_model=ProbeOutput
            )
    assert caught.value.code == "MODEL_SCHEMA_INVALID"
    assert caught.value.details["reason"] == reason
    assert len(caught.value.attempts) == 1


def frame(delta: dict[str, Any], finish: str | None = None, **extra: Any) -> str:
    return (
        "data: "
        + json.dumps({"choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra})
        + "\n\n"
    )


async def test_stream_text_tools_usage_and_completion(model_settings: Settings) -> None:
    sse = ": keepalive\n\n" + frame({"reasoning_content": "推理"}) + frame({"content": "你好"})
    sse += frame(
        {
            "tool_calls": [
                {"index": 0, "id": "call-1", "function": {"name": "lookup", "arguments": '{"q":'}}
            ]
        }
    )
    sse += frame({"tool_calls": [{"index": 0, "function": {"arguments": '"数据库"}'}}]})
    sse += (
        frame(
            {}, "tool_calls", usage={"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9}
        )
        + "data: [DONE]\n\n"
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        )
    ) as http:
        events = [
            event
            async for event in ChatClient(model_settings, http_client=http).stream(
                [ChatMessage(role="user", content="你好")]
            )
        ]
    assert [event.kind for event in events] == [
        "reasoning",
        "text",
        "tool_call_delta",
        "tool_call_delta",
        "done",
    ]
    assert events[-1].result.tool_calls[0].arguments == {"q": "数据库"}
    assert events[-1].result.usage.total_tokens == 9


class BrokenStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield frame({"content": "部分内容"}).encode()
        raise httpx.ReadError("provider-private-data")

    async def aclose(self) -> None:
        self.closed = True


async def test_interrupted_stream_never_replays_or_finishes(model_settings: Settings) -> None:
    stream = BrokenStream()
    received = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, stream=stream, headers={"content-type": "text/event-stream"}
            )
        )
    ) as http:
        with pytest.raises(ModelError) as caught:
            async for event in ChatClient(model_settings, http_client=http).stream(
                [ChatMessage(role="user", content="测试")]
            ):
                received.append(event)
    assert [event.kind for event in received] == ["text"]
    assert caught.value.details["reason"] == "stream_interrupted"
    assert not caught.value.retryable
    assert len(caught.value.attempts) == 1
    assert caught.value.attempts[0].usage.total_tokens is None
    assert stream.closed


@pytest.mark.parametrize(
    "sse",
    [
        frame({"content": "不完整"}),
        frame({"content": "截断"}, "length") + "data: [DONE]\n\n",
        'data: {"error":{"message":"private"}}\n\n',
        "data: invalid-json\n\n",
    ],
)
async def test_invalid_stream_has_no_done(model_settings: Settings, sse: str) -> None:
    received = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        )
    ) as http:
        with pytest.raises(ModelError):
            async for event in ChatClient(model_settings, http_client=http).stream(
                [ChatMessage(role="user", content="测试")]
            ):
                received.append(event)
    assert "done" not in [event.kind for event in received]


@pytest.mark.parametrize("vectors", [[], [[0.1, 0.2]], [[float("nan")] * 512]])
async def test_embedding_shape_and_values(
    model_settings: Settings, monkeypatch: pytest.MonkeyPatch, vectors: list[list[float]]
) -> None:
    client = EmbeddingClient(model_settings)
    monkeypatch.setattr(client, "_embed", lambda *_: vectors)
    with pytest.raises(ModelError) as caught:
        await client.embed_texts(["中文"])
    assert caught.value.code == "MODEL_SCHEMA_INVALID"


async def test_embedding_offloads_cpu_and_records_profile(
    model_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    thread = threading.get_ident()
    worker = []
    client = EmbeddingClient(model_settings)

    def infer(*_: Any) -> list[list[float]]:
        worker.append(threading.get_ident())
        return [[0.1] * 512, [0.2] * 512]

    monkeypatch.setattr(client, "_embed", infer)
    result = await client.embed_texts(["中文一", "中文二"])
    assert len(result.vectors) == 2
    assert worker[0] != thread
    assert result.profile == model_settings.embedding_profile
    assert result.dimension == 512
    assert result.usage.total_tokens is None


async def test_unconfigured_ai_fails_before_network(model_settings: Settings) -> None:
    settings = model_settings.model_copy(update={"llm_api_key": SecretStr("")})
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: pytest.fail("must not make a network call"))
    ) as http:
        with pytest.raises(ModelError, match="模型服务"):
            await ChatClient(settings, http_client=http).complete(
                [ChatMessage(role="user", content="测试")]
            )


async def test_local_model_load_is_pinned_and_reused(
    model_settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    import hashlib
    from types import SimpleNamespace

    weight = tmp_path / "model_optimized.onnx"
    weight.write_bytes(b"test-only-weight")
    configuration = model_settings.model_copy(
        update={
            "embedding_model_path": tmp_path,
            "embedding_model_sha256": hashlib.sha256(weight.read_bytes()).hexdigest(),
        }
    )
    loads = []
    inputs = []

    class FakeEmbedding:
        def __init__(self, **kwargs: Any) -> None:
            loads.append(kwargs)

        def embed(self, texts: list[str], **_: Any) -> list[Any]:
            inputs.extend(texts)
            return [SimpleNamespace(tolist=lambda: [0.1] * 512) for _ in texts]

    monkeypatch.setattr("devpilot.llm.embeddings.TextEmbedding", FakeEmbedding)
    client = EmbeddingClient(configuration)
    await client.embed_texts(["文档"])
    await client.embed_texts(["问题"], purpose="query")
    assert len(loads) == 1
    assert loads[0]["providers"] == ["CPUExecutionProvider"]
    assert loads[0]["specific_model_path"] == str(tmp_path)
    assert inputs[1] == "为这个句子生成表示以用于检索相关文章：问题"
    weight.write_bytes(b"changed-weight")
    with pytest.raises(ModelError) as caught:
        await EmbeddingClient(configuration).embed_texts(["文档"])
    assert caught.value.details["reason"] == "embedding_checksum_mismatch"


async def test_embedding_cancellation_waits_for_cpu_thread(
    model_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    entered, release = threading.Event(), threading.Event()
    client = EmbeddingClient(model_settings)

    def infer(*_: Any) -> list[list[float]]:
        entered.set()
        assert release.wait(timeout=5)
        return [[0.1] * 512]

    monkeypatch.setattr(client, "_embed", infer)
    task = asyncio.create_task(client.embed_texts(["文档"]))
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    assert client._lock.locked()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client._lock.locked()


@pytest.mark.parametrize("streaming", [False, True])
async def test_invalid_compression_is_a_schema_error(
    model_settings: Settings, streaming: bool
) -> None:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=httpx.ByteStream(b"invalid-compressed-data"),
            headers={"content-encoding": "gzip", "content-type": "text/event-stream"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ChatClient(model_settings, http_client=http)
        with pytest.raises(ModelError) as caught:
            if streaming:
                async for _ in client.stream([ChatMessage(role="user", content="测试")]):
                    pass
            else:
                await client.complete([ChatMessage(role="user", content="测试")])
    assert caught.value.code == "MODEL_SCHEMA_INVALID"
    assert len(caught.value.attempts) == 1
