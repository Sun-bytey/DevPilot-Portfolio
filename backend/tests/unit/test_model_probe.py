import gzip
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripts import smoke_real_model as probe

from devpilot.config import Settings
from devpilot.llm.embeddings import EmbeddingClient


async def test_probe_budget_blocks_excess_requests() -> None:
    with pytest.raises(ValueError):
        probe.ProbeBudget(0.001)
    budget = probe.ProbeBudget(1)
    body = {"model": "deepseek-flash", "thinking": {"type": "disabled"}, "max_tokens": 128}
    request = httpx.Request("POST", "https://api.deepseek.com/chat/completions", json=body)
    for _ in range(5):
        await budget.before_request(request)
    with pytest.raises(ValueError, match="limit"):
        await budget.before_request(request)
    assert budget.requests == 5


async def test_full_probe_handles_compressed_upstream_and_injected_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://u:p@localhost/test",
        redis_url="redis://localhost/0",
        llm_provider="deepseek",
        llm_base_url="https://api.deepseek.com",
        llm_model="deepseek-flash",
        llm_api_key="test-key",
        embedding_provider="fastembed",
        embedding_model="BAAI/bge-small-zh-v1.5",
        embedding_dim=512,
        embedding_profile="test",
        embedding_model_path=tmp_path,
    )
    monkeypatch.setattr(probe, "get_settings", lambda: settings)
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        message: dict[str, Any] = {"content": "事务回滚"}
        if calls == 2:
            message = {
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "function": {"name": "lookup_document", "arguments": '{"query":"回滚"}'},
                    }
                ],
            }
        if calls == 3:
            message = {"content": '{"language":"中文","answer":"基础验证成功","count":2}'}
        if calls < 4:
            return httpx.Response(
                200, json={"choices": [{"message": message, "finish_reason": "stop"}]}
            )
        content = (
            'data: {"choices":[{"delta":{"content":"中文"},"finish_reason":null}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n"
        ).encode()
        return httpx.Response(
            200,
            content=gzip.compress(content),
            headers={"content-type": "text/event-stream", "content-encoding": "gzip"},
        )

    original_client = httpx.AsyncClient

    def client_factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", httpx.MockTransport(handler))
        return original_client(**kwargs)

    def embed(_: Any, texts: list[str], purpose: str) -> list[list[float]]:
        return [[1.0] * 512] if purpose == "query" else [[1.0] * 512, [0.0] * 512]

    monkeypatch.setattr(probe.httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(EmbeddingClient, "_embed", embed)
    report = tmp_path / "probe.json"
    assert await probe.run_probe(1, report)
    result = json.loads(report.read_text(encoding="utf-8"))
    assert calls == 5
    assert result["actual_requests"] == 5
    assert result["cases"]["stream_interruption"]["passed"]
    assert "test-key" not in report.read_text(encoding="utf-8")
