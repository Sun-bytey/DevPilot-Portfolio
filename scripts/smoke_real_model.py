"""Explicit, bounded real-model probe; excluded from deterministic CI."""

import argparse
import asyncio
import hashlib
import json
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from devpilot.config import PROJECT_ROOT, get_settings
from devpilot.llm.client import ChatClient, ModelError
from devpilot.llm.embeddings import EmbeddingClient
from devpilot.llm.schemas import ChatMessage, ToolDefinition
from pydantic import BaseModel, ConfigDict, Field

PRICE_SOURCE = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
# Checked 2026-10-20: peak cache-miss input 2 CNY/M, output 8 CNY/M.
INPUT_PRICE, OUTPUT_PRICE = 2, 8
MAX_REQUESTS, INPUT_RESERVE, MAX_OUTPUT = 5, 16384, 256


class ProbeOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    language: str
    answer: str
    count: int = Field(ge=0)


class ProbeBudget:
    def __init__(self, budget_cny: float) -> None:
        self.requests = 0
        self.reserved_cny = (
            MAX_REQUESTS
            * (INPUT_RESERVE * INPUT_PRICE + MAX_OUTPUT * OUTPUT_PRICE)
            / 1_000_000
        )
        if not 0 < budget_cny <= 1 or self.reserved_cny > budget_cny:
            raise ValueError("Budget must cover the reservation and be <= 1 CNY")

    async def before_request(self, request: httpx.Request) -> None:
        if self.requests >= MAX_REQUESTS:
            raise ValueError("Probe request limit reached")
        body = json.loads(request.content)
        if (
            request.url != httpx.URL("https://api.deepseek.com/chat/completions")
            or body.get("model") != "deepseek-flash"
            or body.get("thinking") != {"type": "disabled"}
            or not 1 <= body.get("max_tokens", 0) <= MAX_OUTPUT
            or len(request.content) > INPUT_RESERVE - 4096
        ):
            raise ValueError("Probe request outside reserved bounds")
        self.requests += 1


class FaultAfterRealText(httpx.AsyncByteStream):
    """Inject a local read failure after relaying one actual upstream text event."""

    def __init__(self, response: httpx.Response) -> None:
        self.response = response

    async def __aiter__(self) -> AsyncIterator[bytes]:
        lines: list[str] = []
        async for line in self.response.aiter_lines():
            if line:
                lines.append(line)
                continue
            if not lines:
                continue
            event = "\n".join(lines)
            lines.clear()
            yield (event + "\n\n").encode()
            if event.startswith("data:") and event[5:].strip() != "[DONE]":
                body = json.loads(event[5:])
                if any(
                    choice.get("delta", {}).get("content") for choice in body["choices"]
                ):
                    raise httpx.ReadError("S01 locally injected upstream interruption")

    async def aclose(self) -> None:
        await self.response.aclose()


async def run_probe(budget_cny: float, destination: Path) -> bool:
    settings = get_settings().model_copy(update={"llm_max_retries": 0})
    if settings.llm_provider != "deepseek" or settings.llm_model != "deepseek-flash":
        raise ValueError("Probe limited to the authorized DeepSeek Flash model")
    budget = ProbeBudget(budget_cny)
    report: dict[str, Any] = {
        "started_at": datetime.now(UTC).isoformat(),
        "chat_model": settings.llm_model,
        "base_url": settings.llm_base_url,
        "thinking": "disabled",
        "structured_output_mode": "JSON Output plus local strict Pydantic validation",
        "budget_cny": budget_cny,
        "conservative_reserved_cny": budget.reserved_cny,
        "price_source": PRICE_SOURCE,
        "price_checked_at": "2026-10-20",
        "input_reserve_tokens_per_request": INPUT_RESERVE,
        "max_output_tokens": MAX_OUTPUT,
        "max_requests": MAX_REQUESTS,
        "automatic_retries": 0,
        "cases": {},
    }
    cases = report["cases"]
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(settings.llm_timeout_seconds, connect=5),
        event_hooks={"request": [budget.before_request]},
    ) as http:
        client = ChatClient(settings, http_client=http)
        try:
            result = await client.complete(
                [ChatMessage(role="user", content="请用中文简短解释事务回滚。")],
                max_tokens=128,
            )
            chinese = result.content or ""
            cases["chinese_chat"] = {
                "passed": any("\u4e00" <= c <= "\u9fff" for c in chinese),
                "response": result.model_dump(mode="json"),
            }
            tool = ToolDefinition(
                name="lookup_document",
                description="根据关键词查询项目文档",
                parameters={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                    "additionalProperties": False,
                },
            )
            result = await client.complete(
                [ChatMessage(role="user", content="调用文档查询工具搜索事务回滚。")],
                tools=[tool],
                tool_choice="required",
                max_tokens=128,
            )
            cases["tool_call"] = {
                "passed": bool(result.tool_calls)
                and all(
                    item.name == "lookup_document"
                    and isinstance(item.arguments.get("query"), str)
                    and bool(item.arguments["query"])
                    and set(item.arguments) == {"query"}
                    for item in result.tool_calls
                ),
                "response": result.model_dump(mode="json"),
                "tool_executed": False,
            }
            result = await client.complete(
                [
                    ChatMessage(
                        role="user",
                        content='返回 JSON：language 为 "中文"，answer 为 "基础验证成功"，count 为整数 2。',
                    )
                ],
                response_model=ProbeOutput,
                max_tokens=128,
            )
            cases["structured_output"] = {
                "passed": result.structured
                == {"language": "中文", "answer": "基础验证成功", "count": 2},
                "response": result.model_dump(mode="json"),
            }
            events = [
                event
                async for event in client.stream(
                    [
                        ChatMessage(
                            role="user", content="请用中文简短说明数据库连接池。"
                        )
                    ],
                    max_tokens=128,
                )
            ]
            cases["stream_complete"] = {
                "passed": bool(events) and events[-1].kind == "done",
                "events": [event.model_dump(mode="json") for event in events],
            }

            async def inject(request: httpx.Request) -> httpx.Response:
                upstream = await http.send(request, stream=True)
                if upstream.status_code != 200:
                    return upstream
                headers = {
                    key: value
                    for key, value in upstream.headers.items()
                    if key.lower() not in {"content-encoding", "content-length"}
                }
                return httpx.Response(
                    200, headers=headers, stream=FaultAfterRealText(upstream)
                )

            received = []
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(inject)
            ) as fault_http:
                fault_client = ChatClient(settings, http_client=fault_http)
                try:
                    async for event in fault_client.stream(
                        [ChatMessage(role="user", content="请用中文说明事务隔离。")],
                        max_tokens=128,
                    ):
                        received.append(event)
                    cases["stream_interruption"] = {
                        "passed": False,
                        "reason": "no error raised",
                    }
                except ModelError as exc:
                    cases["stream_interruption"] = {
                        "passed": any(item.kind == "text" for item in received)
                        and all(item.kind != "done" for item in received)
                        and exc.details["reason"] == "stream_interrupted",
                        "fault_origin": "local transport after real text; not provider fault",
                        "error_code": exc.code,
                        "details": exc.details,
                        "attempts": [
                            item.model_dump(mode="json") for item in exc.attempts
                        ],
                    }
        except ModelError as exc:
            cases["chat_probe_error"] = {
                "passed": False,
                "code": exc.code,
                "details": exc.details,
                "attempts": [item.model_dump(mode="json") for item in exc.attempts],
            }
    try:
        embedder = EmbeddingClient(settings)
        result = await embedder.embed_texts(
            ["数据库连接失败时检查主机、端口和凭据。", "请假需要提交申请。"]
        )
        query = await embedder.embed_texts(["数据库连不上怎么办？"], purpose="query")
        similarities = [
            sum(a * b for a, b in zip(query.vectors[0], vector, strict=True))
            for vector in result.vectors
        ]
        model_path = settings.embedding_model_path
        if model_path is None:
            raise ValueError("Pinned model path required for the probe")
        if not model_path.is_absolute():
            model_path = PROJECT_ROOT / model_path
        files = {}
        for path in sorted(model_path.iterdir()):
            if path.is_file():
                with path.open("rb") as stream:
                    files[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
        cases["local_batch_embedding"] = {
            "passed": result.dimension == 512
            and len(result.vectors) == 2
            and similarities[0] > similarities[1],
            "model": result.model,
            "profile": result.profile,
            "dimension": result.dimension,
            "batch_size": len(result.vectors),
            "duration_ms": result.duration_ms,
            "query_duration_ms": query.duration_ms,
            "similarities": similarities,
            "provider_api_cost_cny": 0,
            "runtime": "FastEmbed CPU / ONNX Runtime",
            "model_revision": model_path.name,
            "files_sha256": files,
        }
    except (ModelError, ValueError, OSError) as exc:
        cases["local_batch_embedding"] = {
            "passed": False,
            "error_type": type(exc).__name__,
        }
    report["actual_requests"] = budget.requests
    report["passed"] = (
        all(case["passed"] for case in cases.values()) and len(cases) == 6
    )
    report["billing_note"] = (
        "Current published peak prices; byte-level input allowance plus overhead. "
        "Interrupted usage unknown; reservation includes full output cap. "
        "Provider invoice authoritative; not an account-wide spending cap."
    )
    report["finished_at"] = datetime.now(UTC).isoformat()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(
        json.dumps(
            {
                "passed": report["passed"],
                "actual_requests": budget.requests,
                "reserved_cny": budget.reserved_cny,
                "report": str(destination),
            },
            ensure_ascii=False,
        )
    )
    return bool(report["passed"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-paid-calls", action="store_true")
    parser.add_argument("--budget-cny", type=float, required=True)
    parser.add_argument(
        "--report",
        type=Path,
        default=PROJECT_ROOT / "docs/acceptance/S01-model-capabilities.json",
    )
    args = parser.parse_args()
    if not args.allow_paid_calls:
        parser.error(
            "Real paid calls require explicit --allow-paid-calls authorization"
        )
    passed = asyncio.run(
        run_probe(args.budget_cny, args.report),
        loop_factory=asyncio.SelectorEventLoop
        if sys.platform == "win32"
        else asyncio.new_event_loop,
    )
    raise SystemExit(0 if passed else 1)


if __name__ == "__main__":
    main()
