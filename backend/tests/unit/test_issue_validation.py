import pytest
from pydantic import ValidationError

from devpilot.issues.schemas import CommentCreate, IssueCreate

VALID = {
    "title": "测试工单标题",
    "description": "问题描述",
    "reproduction_steps": ["步骤"],
    "acceptance_criteria": ["条件"],
}


@pytest.mark.parametrize(
    "overrides",
    [
        {"title": "短"},
        {"title": "x" * 121},
        {"description": " "},
        {"description": "x" * 10001},
        {"reproduction_steps": []},
        {"reproduction_steps": ["步骤"] * 21},
        {"reproduction_steps": ["x" * 501]},
        {"acceptance_criteria": [" "]},
        {"priority": "highest"},
        {"status": "closed"},
        {"metadata": {"origin": "seed"}},
        {"source_approval_id": "00000000-0000-0000-0000-000000000001"},
    ],
)
def test_issue_input_rejects_invalid_or_server_owned_fields(overrides: dict) -> None:
    with pytest.raises(ValidationError):
        IssueCreate.model_validate({**VALID, **overrides})


def test_issue_boundary_fields_and_comment_limits() -> None:
    value = IssueCreate.model_validate(
        {
            **VALID,
            "title": "x" * 120,
            "description": "x" * 10000,
            "reproduction_steps": ["x" * 500] * 20,
            "acceptance_criteria": [" y "],
        }
    )
    assert value.acceptance_criteria == ["y"]
    assert CommentCreate(body=" x ").body == "x"
    for body in (" ", "x" * 5001):
        with pytest.raises(ValidationError):
            CommentCreate(body=body)
