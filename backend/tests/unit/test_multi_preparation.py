import copy

import pytest
from pydantic import ValidationError

from devpilot.agent.coordinator import should_prepare_draft
from devpilot.agent.state import DraftPreparation, SpecialistAnalysis

CANDIDATE = {
    "title": "待执行的规范核验计划",
    "description": "依据可见规范拟定，尚未实际执行。",
    "steps": ["拟重复提交相同请求"],
    "criteria": ["拟核对回执和记录数"],
    "priority": "medium",
    "evidence_ids": ["E1"],
}


@pytest.mark.parametrize(
    "change",
    [
        {"candidate": None},
        {"missing_required_fields": ["验收条件"]},
        {"approved": True},
        {"candidate": {**CANDIDATE, "issue_receipt": {"issue_no": "invented"}}},
        {"candidate": {**CANDIDATE, "steps": []}},
    ],
)
def test_ready_draft_cannot_skip_required_fields_or_claim_authority(change):
    with pytest.raises(ValidationError):
        DraftPreparation.model_validate(
            {
                "status": "ready",
                "summary": "待人工审阅。",
                "candidate": CANDIDATE,
                "missing_required_fields": [],
                **change,
            }
        )


@pytest.mark.parametrize("candidate,missing", [(CANDIDATE, ["条件"]), (None, [])])
def test_incomplete_preparation_requires_a_real_gap_and_no_candidate(candidate, missing):
    with pytest.raises(ValidationError):
        DraftPreparation.model_validate(
            {
                "status": "needs_information",
                "summary": "需要补充。",
                "candidate": candidate,
                "missing_required_fields": missing,
            }
        )


def test_draft_preparation_requires_intent_and_grounded_facts_not_answer_status():
    state = {
        "plan": {"task_type": "draft_issue", "missing_required_fields": []},
        "analysis_result": {
            "status": "insufficient_evidence",
            "observed_facts": [{"text": "可见规范事实", "evidence_ids": ["E1"]}],
            "citations": ["E1"],
            "issue_draft": None,
        },
    }
    assert should_prepare_draft(state)
    for field, value in (("task_type", "analysis"), ("missing_required_fields", ["版本"])):
        changed = copy.deepcopy(state)
        changed["plan"][field] = value
        assert not should_prepare_draft(changed)
    for field, value in (("observed_facts", []), ("citations", []), ("issue_draft", CANDIDATE)):
        changed = copy.deepcopy(state)
        changed["analysis_result"][field] = value
        assert not should_prepare_draft(changed)
    assert state["analysis_result"]["status"] == "insufficient_evidence"


def test_specialist_schema_stays_strict_about_foreign_result_shapes():
    with pytest.raises(ValidationError):
        SpecialistAnalysis.model_validate(
            {"observed_facts": [{"text": "错误格式", "evidence_ids": ["E1"]}]}
        )
    with pytest.raises(ValidationError):
        SpecialistAnalysis.model_validate(
            {"hypotheses": [{"text": "缺验证步骤", "evidence_ids": ["E1"]}]}
        )
