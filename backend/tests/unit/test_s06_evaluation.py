import hashlib
import json

import pytest
from evals.gateway import Budget
from evals.run import evaluate
from evals.schemas import EvaluationSample

from devpilot.config import PROJECT_ROOT


def test_frozen_dataset_hashes_schema_group_separation_and_source_checksums():
    assert callable(evaluate)
    root = PROJECT_ROOT / "evals/datasets"
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    groups = {}
    for split, knowledge, tasks in [("development", 40, 12), ("heldout", 20, 8)]:
        path = root / (split + ".jsonl")
        assert hashlib.sha256(path.read_bytes()).hexdigest() == manifest["splits"][split]["sha256"]
        samples = [
            EvaluationSample.model_validate_json(line)
            for line in path.read_text(encoding="utf-8").splitlines()
        ]
        assert len({item.id for item in samples}) == knowledge + tasks
        assert sum(item.kind == "knowledge" for item in samples) == knowledge
        assert sum(item.kind == "task" for item in samples) == tasks
        assert all(item.split == split for item in samples)
        groups[split] = {item.group for item in samples}
    assert not groups["development"].intersection(groups["heldout"])
    source_path = PROJECT_ROOT / "samples/documents/manifest.json"
    assert (
        hashlib.sha256(source_path.read_bytes()).hexdigest() == manifest["corpus_manifest_sha256"]
    )
    sources = json.loads(source_path.read_text(encoding="utf-8"))["sources"]
    assert len(sources) == 14 and len({item["source_id"] for item in sources}) == 12
    for source in sources:
        assert (
            hashlib.sha256((source_path.parent / source["filename"]).read_bytes()).hexdigest()
            == source["sha256"]
        )


def test_paid_budget_survives_restart_and_retains_unknown_usage(tmp_path):
    path = tmp_path / "budget.json"
    budget = Budget(path, 1)
    body = {"model": "deepseek-flash", "thinking": {"type": "disabled"}, "max_tokens": 3000}
    raw = b" " * 90000
    first = budget.reserve(raw, body)
    budget.finish(first, {})
    resumed = Budget(path, 1)
    assert resumed.used() == first["reserved_cny"]
    while True:
        try:
            resumed.reserve(raw, body)
        except ValueError:
            break
    assert resumed.used() <= 1 and len(resumed.state["requests"]) == 4
    with pytest.raises(ValueError):
        resumed.reserve(raw, {**body, "model": "other-model"})


def test_recorded_usage_releases_only_the_unused_reservation(tmp_path):
    budget = Budget(tmp_path / "budget.json", 1)
    body = {"model": "deepseek-flash", "thinking": {"type": "disabled"}, "max_tokens": 1000}
    row = budget.reserve(b"{}", body)
    budget.finish(
        row, {"id": "fixture-response", "usage": {"prompt_tokens": 100, "completion_tokens": 50}}
    )
    assert budget.used() == pytest.approx((100 * 2 + 50 * 8) / 1_000_000)
    assert budget.used() < row["reserved_cny"]
