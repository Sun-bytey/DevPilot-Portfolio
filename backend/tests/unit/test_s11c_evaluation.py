import copy
import json
from pathlib import Path

import pytest
from evals.costs import preflight_cost_report
from evals.experiment import effective_input, evaluate_batch, preflight
from evals.gateway import (
    AUTHORIZATION_STAGES,
    R1_RETEST_STAGE,
    R2_RETEST_STAGE,
    R3_RETEST_STAGE,
    R4_RETEST_STAGE,
    R5_RETEST_STAGE,
    R6_RETEST_STAGE,
    R7_RETEST_STAGE,
    R8_RETEST_STAGE,
    R9_RETEST_STAGE,
    R10_RETEST_STAGE,
    R11_RETEST_STAGE,
    R12_RETEST_STAGE,
    R13_RETEST_STAGE,
    R14_RETEST_STAGE,
    Budget,
)
from evals.metrics import citation_metrics, formal_summary, strict_retrieval_metrics
from evals.protocol import (
    EvaluationConfig,
    load_samples,
    register,
    source_audit,
    validate_registration,
)
from evals.report import review_form, seal_record, validate_review, write_reports

from devpilot.config import PROJECT_ROOT, get_settings


def registration(repeats=1, phase="preflight", split="development", ids=None):
    return register(
        sorted((PROJECT_ROOT / "evals/configs").glob("*.yaml")),
        split,
        repeats,
        phase,
        ids,
        get_settings(),
    )


def case(plan, slot, **extra):
    return seal_record(
        {
            "case_key": f"{slot['sample_id']}:{slot['config']}:{slot['repeat']}",
            "sample": next(row for row in plan["samples"] if row["id"] == slot["sample_id"]),
            "config": next(row for row in plan["configurations"] if row["name"] == slot["config"]),
            "repeat": slot["repeat"],
            "status": "error",
            **extra,
        }
    )


def test_registration_full_matrix_source_audit_and_tamper(monkeypatch):
    plan = registration(3, "formal", "heldout")
    assert len(plan["slots"]) == 228
    assert source_audit()["original_annotation_human_review"] == "pending"
    validate_registration(plan)
    # Configuration order rotates rather than keeping one retrieval mode first in every round.
    starts = [
        next(
            slot["config"]
            for slot in plan["slots"]
            if slot["sample_id"] == "K-H-001" and slot["repeat"] == repeat
        )
        for repeat in (1, 2, 3)
    ]
    assert len(set(starts)) == 3
    changed = copy.deepcopy(plan)
    changed["slots"].pop()
    with pytest.raises(ValueError, match="contents changed"):
        validate_registration(changed)
    monkeypatch.setattr("evals.protocol.implementation_snapshot", lambda: {})
    with pytest.raises(ValueError, match="Implementation"):
        validate_registration(plan)


def test_formal_v2_registers_new_split_and_protocol():
    plan = registration(3, "formal-v2", "heldout-v2")
    assert plan["phase"] == "formal-v2"
    assert plan["split"] == "heldout-v2"
    assert plan["protocol"]["version"] == "s11c-execution-v2"
    assert len(plan["slots"]) == 228
    assert len(plan["samples"]) == 28
    assert {row["kind"] for row in plan["samples"]} == {"knowledge", "task"}
    assert {task["sample_id"] for task in plan["protocol"]["tasks"]} == {
        f"T-V2-{index:03d}" for index in range(1, 9)
    }
    assert {slot["sample_id"] for slot in plan["slots"]} == {row["id"] for row in plan["samples"]}


@pytest.mark.parametrize(
    "split,repeats,ids",
    [
        ("heldout", 3, None),
        ("heldout-v2", 1, None),
        ("heldout-v2", 3, ["K-V2-001"]),
    ],
)
def test_formal_v2_rejects_scope_changes(split, repeats, ids):
    with pytest.raises(ValueError):
        registration(repeats, "formal-v2", split, ids)


async def test_formal_v2_register_only_does_not_start_gateway(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Formal-v2 registration must not start a paid gateway")

    monkeypatch.setattr("evals.experiment.secrets.token_urlsafe", forbidden)
    monkeypatch.setattr("evals.experiment.EvaluationEnvironment", forbidden)
    output = tmp_path / "formal-v2-registration"
    await evaluate_batch(output, False, phase="formal-v2", register_only=True)
    plan = json.loads((output / "registration.json").read_text("utf-8"))
    assert plan["phase"] == "formal-v2"
    assert plan["split"] == "heldout-v2"
    assert len(plan["slots"]) == 228
    assert plan["paid_execution"]["stage"] == "S11C-formal-v2"
    assert plan["paid_execution"]["cumulative_budget_cny"] is None
    assert not plan["paid_execution"]["explicit_paid_flag"]
    assert not (output / "budget-snapshot.json").exists()


@pytest.mark.parametrize(
    "name,configs,samples",
    [
        (
            "retrieval",
            ("vector", "hybrid", "hybrid-rerank"),
            ("K-V2-001", "K-V2-002", "K-V2-003"),
        ),
        (
            "single",
            ("single-agent",),
            ("T-V2-001", "T-V2-002", "T-V2-003", "T-V2-004", "T-V2-005", "T-V2-006"),
        ),
        ("multi", ("multi-agent",), ("T-V2-006", "T-V2-007")),
    ],
)
async def test_formal_v2_retest_preregisters_only_approved_slots(
    tmp_path, monkeypatch, name, configs, samples
):
    def forbidden(*args, **kwargs):
        pytest.fail("Registration and rejected paid starts must not start the gateway")

    monkeypatch.setattr("evals.experiment.secrets.token_urlsafe", forbidden)
    monkeypatch.setattr("evals.experiment.EvaluationEnvironment", forbidden)
    phase = f"formal-v2-retest-{name}"
    output = tmp_path / name
    await evaluate_batch(output, False, phase=phase, register_only=True)
    preregistration = output / "registration.json"
    plan = json.loads(preregistration.read_text("utf-8"))
    validate_registration(plan)
    assert plan["split"] == "heldout-v2"
    assert plan["protocol"]["version"] == "s11c-execution-v2"
    assert {(slot["sample_id"], slot["config"], slot["repeat"]) for slot in plan["slots"]} == {
        (sample_id, config, repeat)
        for sample_id in samples
        for config in configs
        for repeat in (1, 2, 3)
    }
    assert len(plan["slots"]) == len(samples) * len(configs) * 3
    assert plan["paid_execution"]["stage"] == f"S11C-{phase}"
    assert plan["paid_execution"]["cumulative_budget_cny"] is None
    assert plan["paid_execution"]["explicit_paid_flag"] is False
    assert not (output / "budget-snapshot.json").exists()

    paid = tmp_path / "paid"
    with pytest.raises(ValueError, match="Unsupported stage or budget"):
        await evaluate_batch(paid, True, phase=phase, budget_cny=1.01)
    with pytest.raises(ValueError, match="preregistration is required"):
        await evaluate_batch(paid, True, phase=phase, budget_cny=1)
    with pytest.raises(ValueError, match="fixed samples"):
        await evaluate_batch(paid, False, phase=phase, repeats=2, register_only=True)
    with pytest.raises(ValueError, match="fixed samples"):
        await evaluate_batch(
            paid,
            False,
            phase=phase,
            register_only=True,
            config_paths=[PROJECT_ROOT / "evals/configs" / "hybrid.yaml"],
        )

    wrong = tmp_path / "wrong"
    await evaluate_batch(wrong, False, phase="formal-v2", register_only=True)
    with pytest.raises(ValueError, match="match its zero-cost preregistration"):
        await evaluate_batch(
            paid,
            True,
            phase=phase,
            budget_cny=1,
            preregistration=wrong / "registration.json",
        )
    assert not paid.exists()


@pytest.mark.parametrize(
    "split,repeats,phase,ids",
    [
        ("development", 3, "formal", None),
        ("heldout", 1, "formal", None),
        ("heldout", 3, "formal", ["K-H-001"]),
        ("heldout", 1, "preflight", None),
    ],
)
def test_registration_rejects_scope_changes(split, repeats, phase, ids):
    with pytest.raises(ValueError):
        registration(repeats, phase, split, ids)


def test_config_and_context_are_explicit_and_bounded():
    config = {
        "version": "s11c-config-v1",
        "name": "bad",
        "kind": "task",
        "agent_mode": "rag",
        "retrieval_mode": "hybrid",
    }
    with pytest.raises(ValueError):
        EvaluationConfig.model_validate(config)
    sample = next(row.model_dump() for row in load_samples("development") if row.id == "T-D-003")
    assert effective_input(sample, "draft").startswith(sample["question"])
    assert "未实际运行该实验" in effective_input(sample, "draft")
    with pytest.raises(ValueError, match="only implements"):
        effective_input(sample, "wrong_hash")


def test_strict_retrieval_identity_and_citation_availability():
    label = (
        next(row for row in load_samples("development") if row.id == "K-D-001")
        .relevant_sources[0]
        .model_dump()
    )
    hit = {"version_id": "v", "locator": {"line_start": 7, "line_end": 7}}
    assert strict_retrieval_metrics([label], [hit], {"v": label})["recall_at_8"] == 1
    for field in ("source_id", "product_version", "filename"):
        assert (
            strict_retrieval_metrics([label], [hit], {"v": {**label, field: "wrong"}})[
                "recall_at_8"
            ]
            == 0
        )
    assert strict_retrieval_metrics([], [], {})["recall_at_8"] is None
    run = {
        "result": {"citations": ["E1", "E2"]},
        "evidence": [
            {"id": "one", "label": "E1"},
            {"id": "two", "label": "E2", "source_unavailable": True},
        ],
    }
    assert citation_metrics(run, [{"id": "one", "source": {}}]) == {
        "provided": 2,
        "valid": 1,
        "rate": 0.5,
    }
    assert citation_metrics({}, [])["rate"] is None


def test_failures_incomplete_rounds_duplicate_slots_and_human_pending(tmp_path):
    plan = registration(ids=["K-D-001"])
    rows = [case(plan, slot) for slot in plan["slots"]]
    summary = formal_summary(rows, plan)
    assert summary["complete"]
    assert all(group["recall_at_8"] == 0 for group in summary["groups"][:3])
    assert summary["semantic_status"] == "pending_human_review"
    assert all(group["citation_support_human"] is None for group in summary["groups"])
    incomplete = formal_summary(rows[:-1], plan)
    assert not incomplete["complete"]
    assert any(
        not group["complete"] and group["recall_at_8"] is None for group in incomplete["groups"]
    )
    with pytest.raises(ValueError, match="Duplicate"):
        formal_summary(rows + rows[:1], plan)
    modified = copy.deepcopy(rows)
    modified[0]["status"] = "recorded"
    with pytest.raises(ValueError, match="artifact changed"):
        formal_summary(modified, plan)
    (tmp_path / "manual-review.jsonl").write_text("human-owned", "utf-8")
    write_reports(tmp_path, plan, rows, summary)
    assert (tmp_path / "manual-review.jsonl").read_text("utf-8") == "human-owned"


def test_review_requires_real_confirmation_and_immutable_sample():
    plan = registration(ids=["K-D-001"])
    row = case(plan, plan["slots"][0], run={"result": {"summary": "需要核对原文。"}})
    review = review_form(row)
    validate_review(review, row)
    review["status"] = "confirmed"
    with pytest.raises(ValueError, match="identity and review time"):
        validate_review(review, row)
    review.update(
        reviewer_name="unit-test-fixture",
        reviewed_at="2026-11-16T17:00:00+08:00",
        annotation_confirmed=True,
        all_factual_claims_reviewed=True,
        no_critical_fabrication=True,
        answer_usable=True,
    )
    for claim in review["assertions"]:
        claim.update(is_factual=False)
    validate_review(review, row)
    review["answer_usable"] = 1
    with pytest.raises(ValueError, match="outcome"):
        validate_review(review, row)
    review["answer_usable"] = True
    review["answerable"] = False
    with pytest.raises(ValueError, match="denominator"):
        validate_review(review, row)


def test_preflight_budget_is_separate_persistent_and_cannot_authorize_formal(tmp_path):
    path = tmp_path / "preflight.json"
    budget = Budget(path, 1, "S11C-preflight")
    row = budget.reserve(
        b"{}", {"model": "deepseek-flash", "thinking": {"type": "disabled"}, "max_tokens": 1000}
    )
    budget.finish(row, {})
    assert Budget(path, 1, "S11C-preflight").used() == row["reserved_cny"]
    with pytest.raises(ValueError):
        Budget(path, 1, "S11B")
    with pytest.raises(ValueError):
        Budget(tmp_path / "formal.json", 20, "S11C-formal")
    Budget(tmp_path / "formal-v2.json", 10, "S11C-formal-v2")
    with pytest.raises(ValueError):
        Budget(tmp_path / "formal-v2-over.json", 11, "S11C-formal-v2")


def test_formal_v2_is_an_authorized_gateway_stage():
    assert "S11C-formal-v2" in AUTHORIZATION_STAGES


async def test_preflight_never_calls_without_explicit_flag(tmp_path):
    output = tmp_path / "unstarted"
    with pytest.raises(ValueError, match="Explicit"):
        await preflight(output, False)
    assert not output.exists()


@pytest.mark.parametrize(
    "phase,stage,graph",
    [
        ("r2-retest", R2_RETEST_STAGE, "multi-agent-v3"),
        ("r3-retest", R3_RETEST_STAGE, "multi-agent-v4"),
        ("r4-retest", R4_RETEST_STAGE, "multi-agent-v5"),
        ("r5-retest", R5_RETEST_STAGE, "multi-agent-v6"),
        ("r6-retest", R6_RETEST_STAGE, "multi-agent-v7"),
        ("r7-retest", R7_RETEST_STAGE, "multi-agent-v8"),
        ("r8-retest", R8_RETEST_STAGE, "multi-agent-v9"),
        ("r9-retest", R9_RETEST_STAGE, "multi-agent-v10"),
        ("r10-retest", R10_RETEST_STAGE, "multi-agent-v11"),
        ("r11-retest", R11_RETEST_STAGE, "multi-agent-v12"),
        ("r12-retest", R12_RETEST_STAGE, "multi-agent-v13"),
        ("r13-retest", R13_RETEST_STAGE, "multi-agent-v14"),
        ("r14-retest", R14_RETEST_STAGE, "multi-agent-v15"),
    ],
)
async def test_retest_register_only_freezes_six_slots_without_starting_gateway(
    tmp_path, monkeypatch, phase, stage, graph
):
    from devpilot.runs.runner import pipeline_snapshot

    def forbidden(*args, **kwargs):
        pytest.fail("Registration must not start a paid gateway")

    if phase != "r14-retest":

        def historical_pipeline(settings, mode):
            snapshot = pipeline_snapshot(settings, mode)
            if mode == "multi":
                snapshot["graph_version"] = graph
            return snapshot

        monkeypatch.setattr("devpilot.runs.runner.pipeline_snapshot", historical_pipeline)
    monkeypatch.setattr("evals.experiment.secrets.token_urlsafe", forbidden)
    monkeypatch.setattr("evals.experiment.EvaluationEnvironment", forbidden)
    output = tmp_path / "registration-only"
    await evaluate_batch(output, False, phase=phase, register_only=True)
    plan = json.loads((output / "registration.json").read_text("utf-8"))
    assert plan["paid_execution"]["stage"] == stage
    assert plan["application"]["graphs"]["multi"]["graph_version"] == graph
    assert plan["paid_execution"]["cumulative_budget_cny"] is None
    assert not plan["paid_execution"]["explicit_paid_flag"]
    assert {(slot["sample_id"], slot["config"], slot["repeat"]) for slot in plan["slots"]} == {
        (sample, "multi-agent", repeat) for sample in ("T-D-003", "T-D-005") for repeat in (1, 2, 3)
    }
    assert not (output / "budget-snapshot.json").exists()


async def test_r2_paid_execution_requires_distinct_budget(tmp_path):
    output = tmp_path / "unapproved"
    with pytest.raises(ValueError, match="separately authorized"):
        await evaluate_batch(output, True, phase="r2-retest")
    assert not output.exists()
    old = tmp_path / "old-budget.json"
    Budget(old, 1, R1_RETEST_STAGE)
    with pytest.raises(ValueError, match="cannot change"):
        Budget(old, 1, R2_RETEST_STAGE)
    with pytest.raises(ValueError, match="exceeds"):
        Budget(tmp_path / "r2-budget.json", 2, R2_RETEST_STAGE)
    budget = Budget(tmp_path / "r2-budget.json", 0.01, R2_RETEST_STAGE)
    with pytest.raises(ValueError, match="exhausted"):
        budget.reserve(
            b"{}", {"model": "deepseek-flash", "thinking": {"type": "disabled"}, "max_tokens": 512}
        )
    assert budget.used() == 0


@pytest.mark.parametrize(
    "phase,stage,previous",
    [
        ("r3-retest", R3_RETEST_STAGE, R2_RETEST_STAGE),
        ("r4-retest", R4_RETEST_STAGE, R3_RETEST_STAGE),
        ("r5-retest", R5_RETEST_STAGE, R4_RETEST_STAGE),
        ("r6-retest", R6_RETEST_STAGE, R5_RETEST_STAGE),
        ("r7-retest", R7_RETEST_STAGE, R6_RETEST_STAGE),
        ("r8-retest", R8_RETEST_STAGE, R7_RETEST_STAGE),
        ("r9-retest", R9_RETEST_STAGE, R8_RETEST_STAGE),
        ("r10-retest", R10_RETEST_STAGE, R9_RETEST_STAGE),
        ("r11-retest", R11_RETEST_STAGE, R10_RETEST_STAGE),
        ("r12-retest", R12_RETEST_STAGE, R11_RETEST_STAGE),
        ("r13-retest", R13_RETEST_STAGE, R12_RETEST_STAGE),
        ("r14-retest", R14_RETEST_STAGE, R13_RETEST_STAGE),
        ("formal-v2-retest-retrieval", "S11C-formal-v2-retest-retrieval", "S11C-formal-v2"),
        ("formal-v2-retest-single", "S11C-formal-v2-retest-single", "S11C-formal-v2"),
        ("formal-v2-retest-multi", "S11C-formal-v2-retest-multi", "S11C-formal-v2"),
    ],
)
async def test_retest_budget_refusal_stops_all_further_requests_and_survives_restart(
    tmp_path, phase, stage, previous
):
    with pytest.raises(ValueError, match="separately authorized"):
        await evaluate_batch(tmp_path / "unapproved", True, phase=phase)
    old = tmp_path / "historical-budget.json"
    Budget(old, 1, previous)
    with pytest.raises(ValueError, match="cannot change"):
        Budget(old, 1, stage)
    path = tmp_path / "current-budget.json"
    budget = Budget(path, 0.01, stage)
    body = {"model": "deepseek-flash", "thinking": {"type": "disabled"}, "max_tokens": 512}
    with pytest.raises(ValueError, match="exhausted"):
        budget.reserve(b"{}", body)
    reopened = Budget(path, 0.01, stage)
    with pytest.raises(ValueError, match="exhausted"):
        reopened.reserve(b"{}", {**body, "max_tokens": 1})
    assert reopened.used() == 0


@pytest.mark.parametrize(
    "phase",
    [
        "r1-retest",
        "r2-retest",
        "r3-retest",
        "r4-retest",
        "r5-retest",
        "r6-retest",
        "r7-retest",
        "r8-retest",
    ],
)
async def test_old_retest_entry_cannot_archive_current_v10(tmp_path, phase):
    output = tmp_path / "wrong-version"
    with pytest.raises(ValueError, match="graph version"):
        await evaluate_batch(output, False, phase=phase, register_only=True)
    assert not output.exists()


def test_preflight_cost_projection_and_usage_mismatch():
    configurations = ("vector", "hybrid", "hybrid-rerank", "single-agent", "multi-agent")
    rows = []
    ledger = {"stage": "S11C-preflight", "budget_cny": 1, "requests": []}
    measurements = [
        *((name, 12000, 500, 2000, "0.028") for name in configurations),
        ("vector", 1000, 100, 0, "0.0028"),
    ]
    for name, prompt, completion, cached, cost in measurements:
        usage = {
            "input_tokens": prompt,
            "output_tokens": completion,
            "cached_input_tokens": cached,
        }
        rows.append(
            {
                "config": {"name": name},
                "all_case_model_calls": [{"provider": "deepseek", "attempts": [{"usage": usage}]}],
            }
        )
        ledger["requests"].append(
            {
                "status": "usage_recorded",
                "estimated_peak_cost_cny": cost,
                "usage": {
                    "prompt_tokens": prompt,
                    "completion_tokens": completion,
                    "prompt_cache_hit_tokens": cached,
                },
            }
        )
    report = preflight_cost_report(rows, ledger)
    assert report["preflight_conservative_cost_cny"] == "0.1428"
    assert report["recommended_separate_formal_cap_cny"] == "10"
    assert report["formal_raw_slots"] - report["formal_not_applicable_slots"] == 225
    ledger["requests"].pop()
    with pytest.raises(ValueError, match="do not reconcile"):
        preflight_cost_report(rows, ledger)


def test_preregistered_na_and_paired_task_denominators_are_separate():
    plan = registration(3, "formal", "heldout")
    rows = [
        case(
            plan,
            slot,
            status="not_applicable"
            if slot["sample_id"] == "T-H-007" and slot["config"] == "single-agent"
            else "error",
        )
        for slot in plan["slots"]
    ]
    metrics = formal_summary(rows, plan)
    assert metrics["complete"] and len(metrics["paired_common_task_groups"]) == 6
    assert all(group["registered"] == 7 for group in metrics["paired_common_task_groups"])
    single = [group for group in metrics["groups"] if group["config"] == "single-agent"]
    assert all(group["not_applicable"] == 1 and group["human_required"] == 7 for group in single)
    assert all(group["end_to_end_human"] is None for group in metrics["paired_common_task_groups"])
    assert all(
        value is None
        for value in formal_summary([], registration(ids=["K-D-001"]))["three_round_ranges"][
            "vector"
        ].values()
    )


def test_ledger_replace_retries_transient_lock_and_retains_reservation_on_failure(
    monkeypatch, tmp_path
):
    path = tmp_path / "budget.json"
    budget = Budget(path, 1, "S11C-preflight")
    replace = Path.replace
    failures = 1

    def locked_once(source, destination):
        nonlocal failures
        if failures:
            failures -= 1
            raise PermissionError("deterministic Windows sharing violation")
        return replace(source, destination)

    monkeypatch.setattr("evals.gateway.time.sleep", lambda seconds: None)
    monkeypatch.setattr(Path, "replace", locked_once)
    request = budget.reserve(
        b"{}", {"model": "deepseek-flash", "thinking": {"type": "disabled"}, "max_tokens": 1000}
    )
    assert len(json.loads(path.read_text("utf-8"))["requests"]) == 1
    failures = 4
    with pytest.raises(PermissionError):
        budget.finish(request, {"usage": {"prompt_tokens": 100, "completion_tokens": 50}})
    persisted = json.loads(path.read_text("utf-8"))["requests"][0]
    assert persisted["status"] == "reserved"
    assert Budget(path, 1, "S11C-preflight").used() == persisted["reserved_cny"]
