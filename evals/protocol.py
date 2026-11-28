"""Versioned evaluation definitions, separate from the original frozen samples."""

import hashlib
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from devpilot.config import PROJECT_ROOT, Settings
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pypdf import PdfReader

from evals.schemas import EvaluationSample

RETEST_IDS = ["T-D-003", "T-D-005"]
FORMAL_SPLITS = {"formal": "heldout", "formal-v2": "heldout-v2"}
FORMAL_PROTOCOLS = {"formal": "s11c-v1.json", "formal-v2": "s11c-v2.json"}
EVALUATION_SPLITS = ("development", "heldout", "heldout-v2")
V2_RETEST_BATCHES = {
    "formal-v2-retest-retrieval": (
        ("vector", "hybrid", "hybrid-rerank"),
        ("K-V2-001", "K-V2-002", "K-V2-003"),
    ),
    "formal-v2-retest-single": (
        ("single-agent",),
        ("T-V2-001", "T-V2-002", "T-V2-003", "T-V2-004", "T-V2-005", "T-V2-006"),
    ),
    "formal-v2-retest-multi": (
        ("multi-agent",),
        ("T-V2-006", "T-V2-007"),
    ),
}
RETEST_GRAPHS = {
    "r1-retest": "multi-agent-v2",
    "r2-retest": "multi-agent-v3",
    "r3-retest": "multi-agent-v4",
    "r4-retest": "multi-agent-v5",
    "r5-retest": "multi-agent-v6",
    "r6-retest": "multi-agent-v7",
    "r7-retest": "multi-agent-v8",
    "r8-retest": "multi-agent-v9",
    "r9-retest": "multi-agent-v10",
    "r10-retest": "multi-agent-v11",
    "r11-retest": "multi-agent-v12",
    "r12-retest": "multi-agent-v13",
    "r13-retest": "multi-agent-v14",
    "r14-retest": "multi-agent-v15",
}


class EvaluationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal["s11c-config-v1"]
    name: str
    kind: Literal["knowledge", "task"]
    agent_mode: Literal["rag", "single", "multi"]
    retrieval_mode: Literal["vector", "hybrid", "hybrid_rerank"]
    top_k: Literal[8] = 8
    context_tokens: Literal[6000] = 6000

    @model_validator(mode="after")
    def matching_workload(self) -> "EvaluationConfig":
        if (self.kind == "knowledge") != (self.agent_mode == "rag"):
            raise ValueError("Knowledge uses fixed RAG; task comparisons use single or multi")
        if self.kind == "task" and self.retrieval_mode != "hybrid":
            raise ValueError("The paired Agent experiment fixes hybrid retrieval")
        return self


class TaskProtocol(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sample_id: str
    scenario: Literal[
        "issue_query",
        "selected_issue",
        "draft",
        "insufficient",
        "foreign_assignee",
        "tool_budget",
        "tool_timeout",
        "foreign_issue",
        "revoke",
        "source_update",
        "injection",
        "old_revision",
        "wrong_hash",
        "duplicate",
        "reject",
        "expire",
        "foreign_mcp",
        "nested_delegate",
        "cancel_events",
    ]
    context_policy: str
    action: str
    oracle: str
    boundary_probe: bool = False
    applicable_modes: list[Literal["single", "multi"]] = Field(
        default_factory=lambda: ["single", "multi"]
    )


class ExecutionProtocol(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal["s11c-execution-v1", "s11c-execution-v2"]
    approved_scope: str
    repeats: Literal[3]
    application_cache: Literal["cold_for_generation; separate cold/warm retrieval probes"]
    human_review: Literal["required; no automatic semantic verdicts"]
    tasks: list[TaskProtocol]

    @model_validator(mode="after")
    def unique_tasks(self) -> "ExecutionProtocol":
        ids = [task.sample_id for task in self.tasks]
        if len(ids) != len(set(ids)):
            raise ValueError("Task protocol IDs must be unique")
        return self


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
    ).hexdigest()


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_config(path: Path) -> EvaluationConfig:
    # JSON is the intentionally supported YAML subset; no extra YAML dependency is needed.
    return EvaluationConfig.model_validate_json(path.read_text("utf-8"))


def load_samples(split: str) -> list[EvaluationSample]:
    root = PROJECT_ROOT / "evals/datasets"
    manifest = json.loads((root / "manifest.json").read_text("utf-8"))
    path = root / (split + ".jsonl")
    if split not in EVALUATION_SPLITS or file_hash(path) != manifest["splits"][split]["sha256"]:
        raise ValueError("Frozen split hash mismatch")
    values = [
        EvaluationSample.model_validate_json(line)
        for line in path.read_text("utf-8").splitlines()
        if line.strip()
    ]
    if len({row.id for row in values}) != len(values) or any(row.split != split for row in values):
        raise ValueError("Invalid split membership or duplicate sample IDs")
    return values


def source_audit() -> dict[str, Any]:
    manifest = json.loads((PROJECT_ROOT / "evals/datasets/manifest.json").read_text("utf-8"))
    path = PROJECT_ROOT / "samples/documents/manifest.json"
    if file_hash(path) != manifest["corpus_manifest_sha256"]:
        raise ValueError("Frozen corpus manifest mismatch")
    sources = json.loads(path.read_text("utf-8"))["sources"]
    for source in sources:
        if file_hash(path.parent / source["filename"]) != source["sha256"]:
            raise ValueError("Frozen source bytes changed: " + source["filename"])
    groups = {}
    for split in EVALUATION_SPLITS:
        rows = load_samples(split)
        groups[split] = {row.group for row in rows}
        for row in rows:
            for label in row.relevant_sources:
                matches = [
                    item
                    for item in sources
                    if item["filename"] == label.filename
                    and item["source_id"] == label.source_id
                    and item["product_version"] == label.product_version
                ]
                if len(matches) != 1:
                    raise ValueError("Source label identity mismatch: " + row.id)
                axes = [
                    (label.line_start, label.line_end),
                    (label.page_start, label.page_end),
                ]
                if any((start is None) != (end is None) for start, end in axes) or (
                    sum(
                        start is not None and end is not None and 1 <= start <= end
                        for start, end in axes
                    )
                    != 1
                ):
                    raise ValueError("Source locator missing or ambiguous: " + row.id)
                if label.line_end and label.line_end > len(
                    (path.parent / label.filename).read_text("utf-8").splitlines()
                ):
                    raise ValueError("Source line outside file: " + row.id)
                if label.page_end and label.page_end > len(
                    PdfReader(path.parent / label.filename).pages
                ):
                    raise ValueError("Source page outside file: " + row.id)
    for index, split in enumerate(EVALUATION_SPLITS):
        for other in EVALUATION_SPLITS[index + 1 :]:
            if groups[split] & groups[other]:
                raise ValueError(f"Evaluation split groups overlap: {split}/{other}")
    return {
        "corpus_manifest_sha256": file_hash(path),
        "sources": sources,
        "original_annotation_human_review": manifest["independent_human_review"],
    }


def implementation_snapshot() -> dict[str, str]:
    paths = [
        path
        for folder in (PROJECT_ROOT / "backend/src", PROJECT_ROOT / "evals")
        for path in folder.rglob("*")
        if path.is_file() and path.suffix in {".py", ".md", ".json", ".jsonl", ".yaml"}
    ]
    paths.extend(
        [
            PROJECT_ROOT / "scripts/seed.py",
            PROJECT_ROOT / "frontend/src/composables/useRunEvents.ts",
            PROJECT_ROOT / "frontend/src/stores/run.ts",
            PROJECT_ROOT / "frontend/tests/evaluation-events.test.ts",
        ]
    )
    return {path.relative_to(PROJECT_ROOT).as_posix(): file_hash(path) for path in sorted(paths)}


def register(
    config_paths: list[Path],
    split: str,
    repeats: int,
    phase: str,
    sample_ids: list[str] | None,
    settings: Settings,
) -> dict[str, Any]:
    if (
        phase not in {"preflight", *FORMAL_SPLITS, *RETEST_GRAPHS, *V2_RETEST_BATCHES}
        or not 1 <= repeats <= 3
    ):
        raise ValueError("Unsupported phase or repetition count")
    if phase in FORMAL_SPLITS and (split != FORMAL_SPLITS[phase] or repeats != 3 or sample_ids):
        raise ValueError("Formal registration requires the complete frozen split and three repeats")
    if phase == "preflight" and split != "development":
        raise ValueError("Paid preflight may only use development samples")
    configs = [load_config(path) for path in config_paths]
    if phase in RETEST_GRAPHS and (
        split != "development"
        or repeats != 3
        or set(sample_ids or []) != set(RETEST_IDS)
        or len(configs) != 1
        or configs[0].name != "multi-agent"
        or configs[0].agent_mode != "multi"
    ):
        raise ValueError("Retest requires both target development samples in multi, three times")
    if phase in V2_RETEST_BATCHES:
        names, expected_ids = V2_RETEST_BATCHES[phase]
        expected_configs = [
            load_config(PROJECT_ROOT / "evals/configs" / f"{name}.yaml") for name in names
        ]
        if (
            split != FORMAL_SPLITS["formal-v2"]
            or repeats != 3
            or tuple(sample_ids or ()) != expected_ids
            or configs != expected_configs
        ):
            raise ValueError(
                "Formal-v2 retest requires its fixed samples, configurations and three repeats"
            )
    if len({config.name for config in configs}) != len(configs):
        raise ValueError("Duplicate evaluation configurations")
    samples = load_samples(split)
    if sample_ids:
        if not set(sample_ids) <= {row.id for row in samples}:
            raise ValueError("Selected IDs do not belong to the registered split")
        samples = [row for row in samples if row.id in sample_ids]
    protocol_phase = "formal-v2" if phase in V2_RETEST_BATCHES else phase
    protocol_name = FORMAL_PROTOCOLS.get(protocol_phase, "s11c-v1.json")
    protocol = ExecutionProtocol.model_validate_json(
        (PROJECT_ROOT / "evals/protocols" / protocol_name).read_text("utf-8")
    )
    defined = {task.sample_id for task in protocol.tasks}
    if not {row.id for row in samples if row.kind == "task"} <= defined:
        raise ValueError("Execution protocol does not cover every registered task")
    slots = []
    counterbalance = "s11c-v2" if protocol_phase == "formal-v2" else "s11c-v1"
    ordered = sorted(samples, key=lambda row: digest([counterbalance + "-counterbalanced", row.id]))
    for repeat in range(1, repeats + 1):
        for index, row in enumerate(ordered):
            matching = [config for config in configs if config.kind == row.kind]
            if not matching:
                continue
            offset = (index + repeat - 1) % len(matching)
            for config in matching[offset:] + matching[:offset]:
                slots.append({"sample_id": row.id, "config": config.name, "repeat": repeat})
    if not slots:
        raise ValueError("Empty evaluation matrix")
    from devpilot.agent.budget import limits
    from devpilot.runs.runner import pipeline_snapshot

    value = {
        "version": "s11c-registration-v2"
        if protocol_phase == "formal-v2"
        else "s11c-registration-v1",
        "phase": phase,
        "split": split,
        "repeats": repeats,
        "created_at": datetime.now(UTC).isoformat(),
        "base_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=PROJECT_ROOT)
        .decode()
        .strip(),
        "working_tree_dirty": bool(
            subprocess.check_output(["git", "status", "--porcelain"], cwd=PROJECT_ROOT).strip()
        ),
        "configurations": [item.model_dump(mode="json") for item in configs],
        "slots": slots,
        "samples": [sample.model_dump(mode="json") for sample in samples],
        "source_audit": source_audit(),
        "protocol": protocol.model_dump(mode="json"),
        "source_sha256": implementation_snapshot(),
        "application": {
            "model": settings.llm_model,
            "provider": settings.llm_provider,
            "embedding_model": settings.embedding_model,
            "embedding_profile": settings.embedding_profile,
            "embedding_model_sha256": settings.embedding_model_sha256,
            "budget": limits(settings),
            "graphs": {
                mode: pipeline_snapshot(settings, mode) for mode in ("rag", "single", "multi")
            },
        },
        "targets": {
            "recall_at_8": "0.85",
            "mrr_at_8": "0.70",
            "citation_validity": "1.00",
            "citation_support_human": "0.90",
            "answer_usability_human": "0.85",
            "unanswerable_human": "0.90",
            "end_to_end_human": "0.85",
        },
        "human_review": (
            "pending; all registered answers and task outcomes require human confirmation"
        ),
    }
    return {**value, "registration_sha256": digest(value)}


def validate_registration(value: dict[str, Any]) -> None:
    if value.get("registration_sha256") != digest(
        {key: item for key, item in value.items() if key != "registration_sha256"}
    ):
        raise ValueError("Registration contents changed")
    if implementation_snapshot() != value["source_sha256"]:
        raise ValueError("Implementation or frozen inputs changed after registration")
