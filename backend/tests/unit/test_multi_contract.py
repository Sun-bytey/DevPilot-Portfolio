from types import SimpleNamespace

import pytest
from evals.gateway import Budget
from pydantic import ValidationError

from devpilot.agent.specialists import observation
from devpilot.agent.state import DelegationPlan
from devpilot.agent.tools.registry import invoke
from devpilot.agent.tools.schemas import ToolResult
from devpilot.errors import AppError
from devpilot.issues.service import create_from_approval
from devpilot.llm.schemas import ToolCall
from devpilot.mcp.client import connect


@pytest.mark.parametrize(
    "tasks",
    [
        [{"role": "research", "task": "检索", "depends_on": ["research"]}],
        [{"role": "analysis", "task": "核验", "depends_on": ["research"]}],
        [{"role": "research", "task": "检索"}, {"role": "research", "task": "重复"}],
        [
            {"role": "research", "task": "检索", "depends_on": ["analysis"]},
            {"role": "analysis", "task": "核验", "depends_on": ["research"]},
        ],
        [{"role": "writer", "task": "写工单"}],
        [{"role": "research", "task": "检索", "actor_id": "invented"}],
    ],
)
def test_delegation_rejects_cycles_duplicates_and_extra_authority(tasks):
    with pytest.raises(ValidationError):
        DelegationPlan.model_validate({"tasks": tasks})


def test_independent_and_dependent_plans_have_at_most_two_tasks():
    assert DelegationPlan(tasks=[]).tasks == []
    for depends in ([], ["research"]):
        plan = DelegationPlan.model_validate(
            {
                "tasks": [
                    {"role": "research", "task": "查规范"},
                    {"role": "analysis", "task": "核验", "depends_on": depends},
                ]
            }
        )
        assert len(plan.tasks) == 2
        with pytest.raises(ValidationError):
            DelegationPlan.model_validate(
                {"tasks": [*plan.model_dump()["tasks"], {"role": "analysis", "task": "第三项"}]}
            )


@pytest.mark.parametrize("entry", ["tool", "mcp_write", "issue_service"])
async def test_specialist_write_entrypoints_fail_before_accessing_other_context(entry):
    context = SimpleNamespace(specialist_role="research")
    with pytest.raises(AppError) as error:
        if entry == "tool":
            await invoke(context, ToolCall(id="malicious", name="propose_issue", arguments={}))
        elif entry == "mcp_write":
            async with connect(context, write=True):
                pytest.fail("A specialist obtained a write connection")
        else:
            await create_from_approval(context, "forged-group")
    assert error.value.code == "SPECIALIST_TOOL_NOT_ALLOWED"


def test_s11a_budget_is_independent_and_retains_failed_reservations(tmp_path):
    import json

    path = tmp_path / "s11a.json"
    budget = Budget(path, 1, "S11A")
    body = {"model": "deepseek-flash", "thinking": {"type": "disabled"}, "max_tokens": 2000}
    budget.reserve(json.dumps(body).encode(), body)
    used = budget.used()
    assert used > 0 and Budget(path, 1, "S11A").used() == used
    with pytest.raises(ValueError):
        Budget(path, 1, "S10A")


def test_bounded_specialist_observation_preserves_ids_and_full_saved_result():
    import json

    original = ToolResult(
        ok=True,
        data={
            "snapshot": "完整观察" * 3000,
            "hits": [{"evidence_id": "E1", "excerpt": "原始资料" * 2000}],
        },
        evidence_ids=["E1"],
    )
    saved = original.model_dump_json()
    packed = json.loads(observation(original))
    assert original.model_dump_json() == saved
    assert packed["truncated"] and packed["evidence_ids"] == ["E1"]
    assert len(packed["data"]["snapshot"]) + len(packed["data"]["hits"][0]["excerpt"]) <= 1400
