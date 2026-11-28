import json
from decimal import Decimal
from pathlib import Path

import pytest

from devpilot.llm.metering import amount, settle, snapshot
from devpilot.llm.usage import Attempt, Usage


def official(settings):
    return settings.model_copy(
        update={
            "llm_provider": "deepseek",
            "llm_model": "deepseek-flash",
            "llm_base_url": "https://api.deepseek.com/v1",
            "price_table_path": None,
        }
    )


def test_cached_tokens_decimal_cost_and_unknown_retry_are_not_zero(get_settings_fixture):
    settings = official(get_settings_fixture)
    usage = Usage(input_tokens=100, output_tokens=10, cached_input_tokens=20)
    priced = settle(snapshot(settings), [Attempt(number=1, outcome="success", usage=usage)])
    assert priced["cost_estimate"] == "0.000240800000"
    partial = settle(
        snapshot(settings),
        [
            Attempt(number=1, outcome="http_error"),
            Attempt(number=2, outcome="success", usage=usage),
        ],
    )
    assert partial["cost_estimate"] is None and partial["unknown_attempts"] == 1
    assert partial["known_cost_subtotal"] == priced["cost_estimate"]
    assert partial["attempts"][0]["unknown_reason"] == "MISSING_USAGE"
    assert amount(Decimal("0.1") + Decimal("0.2")) == "0.300000000000"


@pytest.mark.parametrize(
    "usage,reason",
    [
        (Usage(), "MISSING_USAGE"),
        (Usage(input_tokens=10, output_tokens=2), "MISSING_CACHE_USAGE"),
        (Usage(input_tokens=10, output_tokens=2, cached_input_tokens=11), "INVALID_USAGE"),
        (
            Usage(input_tokens=10, output_tokens=2, cached_input_tokens=0, reasoning_tokens=1),
            "UNSUPPORTED_REASONING_USAGE",
        ),
    ],
)
def test_unsupported_usage_remains_unknown(get_settings_fixture, usage, reason):
    value = settle(snapshot(official(get_settings_fixture)), [Attempt(number=1, usage=usage)])
    assert value["cost_estimate"] is None and value["attempts"][0]["unknown_reason"] == reason


def test_model_provider_and_endpoint_must_all_match(get_settings_fixture):
    settings = official(get_settings_fixture)
    for changed in (
        {"llm_model": "other"},
        {"llm_provider": "openai-compatible"},
        {"llm_base_url": "https://other.example"},
    ):
        assert snapshot(settings.model_copy(update=changed))["unknown_reason"] == "MISSING_PRICE"
    assert snapshot(settings)["price"]["input_cached"] == "0.04"


def test_broken_or_ambiguous_price_config_is_not_an_invoice(get_settings_fixture, tmp_path):
    settings = official(get_settings_fixture)
    path = tmp_path / "prices.json"
    settings = settings.model_copy(update={"price_table_path": path})
    assert snapshot(settings)["unknown_reason"] == "PRICE_CONFIG_INVALID"
    path.write_text('{"entries": []}', encoding="utf-8")
    assert snapshot(settings)["unknown_reason"] == "PRICE_CONFIG_INVALID"
    from devpilot.llm import metering

    table = json.loads(Path(metering.__file__).with_name("prices.v1.json").read_text("utf-8"))
    table["entries"].append(table["entries"][0])
    path.write_text(json.dumps(table), encoding="utf-8")
    assert snapshot(settings)["unknown_reason"] == "MISSING_PRICE"


def test_local_cpu_price_is_explicit_even_without_api_usage(get_settings_fixture):
    settings = get_settings_fixture.model_copy(update={"embedding_provider": "fastembed"})
    result = settle(snapshot(settings, local=True), [Attempt(number=1)])
    assert result["cost_estimate"] == "0.000000000000"
    assert result["price"]["basis"] == "local_api_charge"


def test_s11b_authorization_is_separate_and_retains_unsettled_reservations(tmp_path):
    from evals.gateway import Budget

    path = tmp_path / "S11B.json"
    budget = Budget(path, 1, "S11B")
    body = {"model": "deepseek-flash", "thinking": {"type": "disabled"}, "max_tokens": 100}
    budget.reserve(json.dumps(body).encode(), body)
    assert Budget(path, 1, "S11B").used() == budget.used() > 0
    with pytest.raises(ValueError):
        Budget(path, 1, "S11A")


@pytest.fixture
def get_settings_fixture():
    from devpilot.config import get_settings

    return get_settings()
