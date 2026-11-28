import json

import pytest
from evals.gateway import Budget
from pydantic import ValidationError

from devpilot.agent.budget import charge
from devpilot.agent.checkpoints import checkpoint_schema
from devpilot.agent.tools.registry import SCHEMAS, definitions
from devpilot.agent.tools.schemas import ReadExcerpt, SearchKnowledge
from devpilot.errors import AppError
from devpilot.spaces.models import Role


@pytest.mark.parametrize("field", ["steps", "tools", "model_requests", "tokens"])
def test_budget_cannot_exceed_limit_or_mutate_previous_totals(field):
    original = {field: 3}
    with pytest.raises(AppError, match="预算"):
        charge(original, {field: 3}, field)
    assert original == {field: 3}


@pytest.mark.parametrize(
    "arguments",
    [
        {"query": "x", "role": "owner"},
        {"query": "x", "top_k": 9},
        {"query": "x", "top_k": "3"},
        {"query": "x", "space_id": "forged"},
    ],
)
def test_tool_parameters_forbid_identity_scope_and_implicit_coercion(arguments):
    with pytest.raises(ValidationError):
        SearchKnowledge.model_validate_json(json.dumps(arguments))


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"evidence_id": "E999"},
        {"version_id": "fake", "locator": {}},
        {"evidence_id": "E1", "locator": {"line_start": 1}},
    ],
)
def test_excerpt_requires_one_real_source_selector(arguments):
    with pytest.raises(ValidationError):
        ReadExcerpt.model_validate_json(json.dumps(arguments))


def test_native_registry_is_read_and_propose_only():
    assert set(SCHEMAS) == {
        "search_knowledge",
        "read_document_excerpt",
        "search_issues",
        "get_issue",
        "propose_issue",
    }
    for definition in definitions(Role.OWNER):
        schema = definition.parameters
        assert schema["additionalProperties"] is False
        assert not {"user_id", "role", "space_id", "sql", "path", "approved"} & set(
            schema["properties"]
        )
    assert len(definitions(Role.VIEWER)) == 4


def test_checkpoint_schemas_are_separate_and_reject_injection():
    assert checkpoint_schema("public") == "devpilot_checkpoints"
    assert checkpoint_schema("s01_test_example") == "s01_test_example_checkpoints"
    with pytest.raises(ValueError):
        checkpoint_schema("public; DROP SCHEMA public")


def test_s07_paid_ledger_is_distinct_and_cannot_reuse_s06_authorization(tmp_path):
    path = tmp_path / "ledger.json"
    Budget(path, 1, "S07")
    with pytest.raises(ValueError):
        Budget(path, 1, "S06")
    body = {
        "model": "deepseek-flash",
        "thinking": {"type": "disabled"},
        "tools": [{"type": "function", "function": {"name": "search_knowledge"}}],
        "max_tokens": 2000,
    }
    row = Budget(path, 1, "S07").reserve(json.dumps(body).encode(), body)
    assert row["reserved_cny"] > 0


def test_decision_context_bounds_old_observations_and_preserves_last_native_tool_pair():
    from devpilot.agent.graph import decision_messages

    old = {
        "ok": True,
        "data": {"hits": [{"evidence_id": "E1", "title": "旧资料", "excerpt": "原文" * 6000}]},
        "evidence_ids": ["E1"],
    }
    state = {
        "messages": [
            {"role": "system", "content": "rules"},
            {"role": "user", "content": "task"},
            {
                "role": "assistant",
                "tool_calls": [{"id": "old", "name": "search_knowledge", "arguments": {}}],
            },
            {"role": "tool", "tool_call_id": "old", "content": json.dumps(old)},
            {
                "role": "assistant",
                "tool_calls": [{"id": "new", "name": "get_issue", "arguments": {}}],
            },
            {"role": "tool", "tool_call_id": "new", "content": "latest-observation"},
        ],
        "observations": [
            {"name": "search_knowledge", "call_id": "old", "result": old},
            {"name": "get_issue", "call_id": "new", "result": {}},
        ],
    }
    messages = decision_messages(state)
    assert messages[-2].tool_calls[0].id == "new"
    assert messages[-1].role == "tool" and messages[-1].tool_call_id == "new"
    summary = json.loads(messages[2].content)["previous_tool_observations"][0]
    assert summary["evidence_ids"] == ["E1"] and summary["truncated"]
    assert len(summary["hits"][0]["excerpt"]) == 300
    assert len(json.dumps([message.model_dump() for message in messages])) < 4000


def test_single_draft_defers_execution_details_and_keeps_real_blockers():
    from devpilot.agent.graph import split_single_missing_fields

    blocking, deferred = split_single_missing_fields(
        "draft_issue",
        [
            "用于提交的测试环境接口地址或提交端点",
            "工单创建目标位置/项目（可选）",
            "期望的回执字段与记录数口径",
            "没有说明是哪个业务流程出现重复提交",
        ],
    )
    assert blocking == ["没有说明是哪个业务流程出现重复提交"]
    assert deferred == [
        "用于提交的测试环境接口地址或提交端点",
        "工单创建目标位置/项目（可选）",
        "期望的回执字段与记录数口径",
    ]
    assert split_single_missing_fields("qa", ["用于提交的测试环境接口地址或提交端点"]) == (
        ["用于提交的测试环境接口地址或提交端点"],
        [],
    )
