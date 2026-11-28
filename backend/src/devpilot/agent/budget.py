from typing import Any

from devpilot.config import Settings
from devpilot.errors import AppError


def limits(settings: Settings) -> dict[str, int | float]:
    return {
        "steps": settings.agent_max_steps,
        "tools": settings.agent_max_tools,
        "model_requests": settings.agent_max_model_requests,
        "tokens": settings.agent_max_tokens,
        "output_tokens": settings.agent_max_output_tokens,
        "active_seconds": settings.agent_timeout_seconds,
        "tool_seconds": settings.agent_tool_timeout_seconds,
        "model_seconds": min(settings.llm_timeout_seconds, 60),
    }


def charge(
    usage: dict[str, Any], configuration: dict[str, int | float], key: str, amount: int = 1
) -> dict[str, Any]:
    value = {**usage, key: usage.get(key, 0) + amount}
    if value[key] > configuration[key]:
        raise AppError("AGENT_BUDGET_EXCEEDED", "本次任务达到执行预算，已停止追加调用。")
    return value
