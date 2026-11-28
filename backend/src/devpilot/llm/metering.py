from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from devpilot.config import PROJECT_ROOT, Settings
from devpilot.llm.usage import Attempt


class Price(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str
    model: str
    base_url: str
    currency: Literal["CNY"]
    unit_tokens: int = Field(gt=0)
    input_uncached: Decimal = Field(ge=0, allow_inf_nan=False)
    input_cached: Decimal = Field(ge=0, allow_inf_nan=False)
    output: Decimal = Field(ge=0, allow_inf_nan=False)
    basis: Literal["peak_upper_bound"]
    source_url: str
    checked_at: date


class PriceTable(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(min_length=1)
    entries: list[Price]


def amount(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.000000000001")), "f")


def snapshot(
    settings: Settings, *, local: bool = False, specialist: str | None = None
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "provider": settings.embedding_provider if local else settings.llm_provider,
        "model": settings.embedding_model if local else settings.llm_model,
        "specialist": specialist,
        "currency": "CNY",
        "price": None,
        "unknown_reason": "MISSING_PRICE",
    }
    if local and settings.embedding_provider == "fastembed":
        return {
            **value,
            "price": {"version": "local-cpu-v1", "basis": "local_api_charge", "currency": "CNY"},
            "unknown_reason": None,
        }
    if local:
        return value
    path = settings.price_table_path or Path(__file__).with_name("prices.v1.json")
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    try:
        table = PriceTable.model_validate_json(path.read_text("utf-8"))
    except (OSError, ValueError):
        return {**value, "unknown_reason": "PRICE_CONFIG_INVALID"}
    matches = [
        price
        for price in table.entries
        if price.provider == settings.llm_provider
        and price.model == settings.llm_model
        and price.base_url.rstrip("/").removesuffix("/v1")
        == settings.llm_base_url.rstrip("/").removesuffix("/v1")
    ]
    if len(matches) == 1:
        value.update(
            price={
                **matches[0].model_dump(mode="json", exclude={"base_url"}),
                "version": table.version,
            },
            unknown_reason=None,
        )
    return value


def settle(value: dict[str, Any], attempts: list[Attempt]) -> dict[str, Any]:
    rows = []
    price = value.get("price")
    for attempt in attempts:
        cost, reason = None, value.get("unknown_reason")
        usage = attempt.usage
        if price and price["basis"] == "local_api_charge":
            cost, reason = Decimal(0), None
        elif price:
            if usage.input_tokens is None or usage.output_tokens is None:
                reason = "MISSING_USAGE"
            elif usage.cached_input_tokens is None:
                reason = "MISSING_CACHE_USAGE"
            elif usage.cached_input_tokens > usage.input_tokens:
                reason = "INVALID_USAGE"
            elif usage.reasoning_tokens:
                reason = "UNSUPPORTED_REASONING_USAGE"
            else:
                cost = (
                    (usage.input_tokens - usage.cached_input_tokens)
                    * Decimal(price["input_uncached"])
                    + usage.cached_input_tokens * Decimal(price["input_cached"])
                    + usage.output_tokens * Decimal(price["output"])
                ) / price["unit_tokens"]
                reason = None
        rows.append(
            {
                **attempt.model_dump(mode="json", exclude={"cost"}),
                "cost_estimate": amount(cost) if cost is not None else None,
                "unknown_reason": reason,
            }
        )
    known = sum(
        (Decimal(row["cost_estimate"]) for row in rows if row["cost_estimate"] is not None),
        Decimal(0),
    )
    unknown = sum(row["cost_estimate"] is None for row in rows)
    return {
        **value,
        "attempts": rows,
        "known_cost_subtotal": amount(known),
        "cost_estimate": amount(known) if rows and not unknown else None,
        "unknown_attempts": unknown,
        "unknown_reason": "ATTEMPTS_UNAVAILABLE" if not rows else None,
    }
