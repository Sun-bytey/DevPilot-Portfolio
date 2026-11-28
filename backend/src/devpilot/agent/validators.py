from devpilot.errors import AppError
from devpilot.runs.schemas import AnalysisResult


def validate_analysis(
    result: AnalysisResult, labels: set[str], *, allow_draft: bool = False
) -> None:
    if result.issue_receipt is not None:
        raise AppError("INVALID_DRAFT", "模型不能生成工单创建回执。")
    cited = set(result.citations)
    used = {
        label
        for item in [*result.observed_facts, *result.hypotheses, *result.conflicts]
        for label in item.evidence_ids
    }
    if result.issue_draft:
        if not allow_draft:
            raise AppError("INVALID_DRAFT", "当前模式不能发布工单候选。")
        used.update(result.issue_draft.evidence_ids)
    if not cited.issubset(labels) or used != cited or len(result.citations) != len(cited):
        raise AppError("INVALID_CITATION", "回答引用不属于本次证据，结果未发布。")
    if result.status == "answered" and not result.observed_facts and not result.conflicts:
        raise AppError("UNSUPPORTED_ANSWER", "回答缺少带引用的事实，结果未发布。")
