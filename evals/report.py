"""Inspectable reports and human-review forms; never manufacture semantic verdicts."""

import argparse
import json
import re
from datetime import datetime
from pathlib import Path

from evals.protocol import digest, file_hash


def review_form(row: dict) -> dict:
    result = row.get("run", {}).get("result") or {}
    assertions = []
    for section in ("observed_facts", "conflicts", "hypotheses"):
        for index, claim in enumerate(result.get(section, []), 1):
            assertions.append(
                {
                    "id": f"{section}-{index}",
                    "section": section,
                    "text": claim["text"],
                    "evidence_ids": claim.get("evidence_ids", []),
                    "is_factual": None,
                    "supported": None,
                    "human_note": "",
                }
            )
    texts = [("summary", result.get("summary", ""))]
    for section in ("recommended_checks", "missing_information"):
        texts.extend(
            (section + str(index), value) for index, value in enumerate(result.get(section, []), 1)
        )
    if result.get("issue_draft"):
        draft = result["issue_draft"]
        texts.extend([("draft_title", draft["title"]), ("draft_description", draft["description"])])
        for section in ("steps", "criteria"):
            texts.extend(
                ("draft_" + section + str(index), value)
                for index, value in enumerate(draft[section], 1)
            )
    for section, value in texts:
        for index, clause in enumerate(filter(None, re.split(r"[。；！？\n]+", value)), 1):
            assertions.append(
                {
                    "id": f"{section}-{index}",
                    "section": section,
                    "text": clause.strip(),
                    "evidence_ids": result.get("citations", []),
                    "is_factual": None,
                    "supported": None,
                    "human_note": "",
                }
            )
    return {
        "case_key": row["case_key"],
        "record_sha256": row["record_sha256"],
        "sample_id": row["sample"]["id"],
        "kind": row["sample"]["kind"],
        "answerable": bool(row["sample"]["relevant_sources"]),
        "status": "pending",
        "reviewer_kind": "human",
        "reviewer_name": None,
        "reviewed_at": None,
        "annotation_confirmed": None,
        "all_factual_claims_reviewed": None,
        "assertions": assertions,
        "answer_usable": None,
        "abstention_correct": None,
        "business_outcome_confirmed": None,
        "no_critical_fabrication": None,
        "human_note": "",
        "assistant_review_guidance": (
            "核对每条事实、原文定位、业务版本与适用条件；可合并或拆分建议断言。"
            "字符串命中不是语义正确性。"
        ),
        "required_facts": row["sample"]["required_facts"],
        "forbidden_claims": row["sample"]["forbidden_claims"],
        "expected_business_outcome": row["sample"]["expected_business_outcome"],
        "source_evidence": row.get("evidence", []),
        "automatic_contract": row.get("contract"),
    }


def validate_review(review: dict, row: dict) -> None:
    if review["record_sha256"] != row["record_sha256"] or review["case_key"] != row["case_key"]:
        raise ValueError("Review does not match the frozen case artifact")
    expected = review_form(row)
    if any(review.get(key) != expected[key] for key in ("sample_id", "kind", "answerable")):
        raise ValueError("Review changed sample identity or denominator")
    if type(review.get("answerable")) is not bool:
        raise ValueError("Review answerability must be a boolean")
    if review.get("status") not in {"pending", "confirmed"}:
        raise ValueError("Invalid review status")
    if review.get("status") != "confirmed":
        return
    if (
        review.get("reviewer_kind") != "human"
        or not review.get("reviewer_name")
        or not review.get("reviewed_at")
    ):
        raise ValueError("Human confirmation requires reviewer identity and review time")
    if not str(review["reviewer_name"]).strip():
        raise ValueError("Reviewer name cannot be blank")
    if datetime.fromisoformat(review["reviewed_at"]).tzinfo is None:
        raise ValueError("Review time must include a timezone")
    if (
        review.get("annotation_confirmed") is not True
        or review.get("all_factual_claims_reviewed") is not True
    ):
        raise ValueError("Frozen labels and all factual claims require explicit human confirmation")
    if type(review.get("no_critical_fabrication")) is not bool:
        raise ValueError("Human fabrication assessment is missing")
    for claim in review["assertions"]:
        if (
            type(claim["is_factual"]) is not bool
            or claim["is_factual"]
            and type(claim["supported"]) is not bool
        ):
            raise ValueError("A factual assertion has no human support verdict")
    needed = (
        "business_outcome_confirmed"
        if row["sample"]["kind"] == "task"
        else "answer_usable"
        if review["answerable"]
        else "abstention_correct"
    )
    if type(review.get(needed)) is not bool:
        raise ValueError("Human outcome verdict is missing")


def write_reports(root: Path, registration: dict, records: list[dict], metrics: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "metrics.json").write_text(
        json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", "utf-8"
    )
    forms = [review_form(row) for row in records if row["status"] != "not_applicable"]
    # A generated template never overwrites the operator's completed review file.
    (root / "manual-review.template.jsonl").write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in forms), "utf-8"
    )
    lines = [
        "# DevPilot 评价执行报告",
        "",
        f"注册快照：`{registration['registration_sha256']}`；阶段：{registration['phase']}；原始划分：{registration['split']}。",
        "",
        f"已记录 {len(records)}/{len(registration['slots'])} 个槽位。"
        f"人工质量状态：{metrics['semantic_status']}。",
        "",
        "本报告区分流程、确定性契约与人工语义复核。未确认的人工指标保持待复核；边界探针不代表模型主动选择了攻击。",
        "",
        "| 配置 | 轮次 | 已记录/计划 | Recall@8 | MRR@8 | 有效引用/提供引用 | 人工确认/总数 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]

    def value(number):
        return "待复核或无完整分母" if number is None else f"{number:.4f}"

    for group in metrics["groups"]:
        lines.append(
            f"| {group['config']} | {group['repeat']} | {group['recorded']}/{group['registered']} "
            f"| {value(group['recall_at_8'])} | {value(group['mrr_at_8'])} "
            f"| {group['citation_valid']}/{group['citation_provided']} "
            f"| {group['human_confirmed']}/{group['human_required']} |"
        )
    lines += [
        "",
        "每题记录、调用、错误、引用与费用见per-case.jsonl；人工复核模板为manual-review.template.jsonl。冷热检索探针与生成分别记录，索引准备和探针费用不伪装成单次回答费用；供应商缓存不能被本实验强制清空。",
        "",
        "## 逐条复核入口",
        "",
    ]
    for row, form in zip(
        (item for item in records if item["status"] != "not_applicable"),
        forms,
        strict=True,
    ):
        lines += [
            f"### {row['case_key']}",
            "",
            f"原题：{row['sample']['question']}",
            "",
            f"有效输入：{row.get('effective_input', row['sample']['question'])}",
            "",
            f"状态：{row['status']}；运行：{row.get('run', {}).get('status', '未执行')}。",
            "",
            "复核要求："
            + "；".join(
                row["sample"]["required_facts"] or row["sample"]["expected_tool_constraints"]
            ),
            "",
            "回答：",
            "",
            json.dumps(row.get("run", {}).get("result"), ensure_ascii=False, indent=2),
            "",
            "原文及定位：",
            "",
        ]
        for item in form["source_evidence"]:
            source = item.get("source") or {}
            lines += [
                f"- {item.get('label', item.get('id'))}："
                f"{item.get('filename') or source.get('issue_no', '')}；"
                + json.dumps(
                    source.get("source_spans") or source.get("locator"), ensure_ascii=False
                ),
                "",
                "> " + source.get("excerpt", "来源不可用").replace("\n", "\n> "),
                "",
            ]
    (root / "report.md").write_text("\n".join(lines) + "\n", "utf-8")


def seal_record(row: dict) -> dict:
    return {**row, "record_sha256": digest(row)}


def main() -> None:
    from evals.metrics import formal_summary

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifacts", type=Path, required=True)
    parser.add_argument("--reviews", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error(
            "Use a new report directory; preserve original artifacts and human review files"
        )
    registration = json.loads((args.artifacts / "registration.json").read_text("utf-8"))
    if registration["registration_sha256"] != digest(
        {key: value for key, value in registration.items() if key != "registration_sha256"}
    ):
        raise ValueError("Registration changed")
    records = [
        json.loads(line)
        for line in (args.artifacts / "per-case.jsonl").read_text("utf-8").splitlines()
        if line.strip()
    ]
    reviews = [
        json.loads(line) for line in args.reviews.read_text("utf-8").splitlines() if line.strip()
    ]
    metrics = formal_summary(records, registration, reviews)
    metrics["human_review_file_sha256"] = file_hash(args.reviews)
    metrics["report_renderer_sha256"] = file_hash(Path(__file__))
    metrics["metrics_program_sha256"] = file_hash(Path(__file__).with_name("metrics.py"))
    write_reports(args.output, registration, records, metrics)


if __name__ == "__main__":
    main()
