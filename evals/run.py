"""Evaluate only the frozen development knowledge split through the existing run API."""

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from devpilot.config import PROJECT_ROOT

from evals.metrics import retrieval_metrics, summarize
from evals.schemas import EvaluationSample


def evaluate(
    base: str,
    sid: str,
    username: str,
    password: str,
    report: Path,
    budget_ledger: Path,
    rerank_count: int = 3,
    sample_ids: list[str] | None = None,
) -> dict:
    if base != "http://127.0.0.1:5103":
        raise ValueError("S06 evaluation targets the isolated local acceptance server")
    budget = json.loads(budget_ledger.read_text(encoding="utf-8"))
    if budget["budget_cny"] > 1:
        raise ValueError("S06 budget exceeds authorization")
    path = PROJECT_ROOT / "evals/datasets/development.jsonl"
    manifest = json.loads((path.parent / "manifest.json").read_text(encoding="utf-8"))
    if hashlib.sha256(path.read_bytes()).hexdigest() != manifest["splits"]["development"]["sha256"]:
        raise ValueError("Development split hash mismatch")
    rows = [
        EvaluationSample.model_validate_json(line).model_dump(mode="json")
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    rows = [row for row in rows if row["kind"] == "knowledge"]
    if sample_ids:
        if not set(sample_ids).issubset({row["id"] for row in rows}):
            raise ValueError("Only development knowledge IDs can be selected")
        rows = [row for row in rows if row["id"] in sample_ids]
    result = {
        "stage": "S06",
        "selected_development_ids": sample_ids,
        "started_at": datetime.now(UTC).isoformat(),
        "cases": [],
        "dataset_sha256": manifest["splits"]["development"]["sha256"],
        "heldout_executed": False,
        "future_agent_tasks_executed": False,
        "rerank_policy": (
            f"first {rerank_count} development questions; "
            "remaining budget prioritizes 40 generation runs"
        ),
        "human_review": (
            "pending; machine source-location labels and structural citation checks only"
        ),
    }
    with httpx.Client(
        base_url=base + "/api/v1",
        headers={"Origin": base},
        timeout=100,
        trust_env=False,
    ) as client:
        login = client.post("/auth/login", json={"username": username, "password": password})
        login.raise_for_status()
        client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
        docs = client.get(f"/spaces/{sid}/documents", params={"limit": 100}).json()["items"]
        filenames = {}
        for doc in docs:
            for version in client.get(f"/spaces/{sid}/documents/{doc['id']}/versions").json()[
                "items"
            ]:
                filenames[version["id"]] = version["filename"]
        conversation = client.post(
            f"/spaces/{sid}/conversations",
            json={"title": "S06 冻结开发集基线"},
            headers={"Idempotency-Key": str(uuid4())},
        )
        conversation.raise_for_status()
        cid = conversation.json()["id"]
        for number, row in enumerate(rows):
            entry = {**row, "retrieval": {}}
            for mode in [
                "vector",
                "hybrid",
                *(["hybrid_rerank"] if number < rerank_count else []),
            ]:
                response = client.post(
                    f"/spaces/{sid}/search",
                    json={
                        "query": row["question"],
                        "product_version": row["product_version"],
                        "config": {"mode": mode},
                    },
                )
                response.raise_for_status()
                search = response.json()
                entry["retrieval"][mode] = {
                    **retrieval_metrics(row["relevant_sources"], search["hits"], filenames),
                    "chunk_ids": [hit["chunk_id"] for hit in search["hits"]],
                    "version_ids": [hit["version_id"] for hit in search["hits"]],
                    "warnings": search["warnings"],
                    "duration_ms": search["duration_ms"],
                }
            started = time.perf_counter()
            response = client.post(
                f"/conversations/{cid}/runs",
                json={
                    "input": row["question"],
                    "product_version": row["product_version"],
                    "agent_mode": "rag",
                    "config": {"mode": "hybrid"},
                },
                headers={"Idempotency-Key": "s06-baseline-" + row["id"]},
            )
            response.raise_for_status()
            run = response.json()
            deadline = time.monotonic() + 150
            while run["status"] in {"queued", "running"}:
                if time.monotonic() > deadline:
                    raise TimeoutError("Baseline run did not reach a terminal state")
                time.sleep(0.4)
                snapshot = client.get(f"/runs/{run['id']}")
                snapshot.raise_for_status()
                run = snapshot.json()
            sources = []
            for evidence in run.get("evidence", []):
                value = client.get(f"/runs/{run['id']}/evidence/{evidence['id']}").json()
                sources.append(value)
            entry.update(
                run=run,
                evidence=sources,
                duration_ms=(time.perf_counter() - started) * 1000,
            )
            result["cases"].append(entry)
            result["summary"] = summarize(result["cases"])
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            print(
                json.dumps(
                    {
                        "sample": row["id"],
                        "status": run["status"],
                        "error": run["error"],
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )
        client.post("/auth/logout").raise_for_status()
    result["finished_at"] = datetime.now(UTC).isoformat()
    result["budget"] = json.loads(budget_ledger.read_text(encoding="utf-8"))
    result["passed_pipeline"] = len(result["cases"]) == len(rows) and all(
        case["run"]["status"] == "succeeded" for case in result["cases"]
    )
    report.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return result


if __name__ == "__main__":
    if any(flag in sys.argv for flag in ("--config", "--phase", "--register-only")):
        from evals.experiment import main

        main()
        raise SystemExit(0)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-paid-calls", action="store_true")
    parser.add_argument("--base-url", default="http://127.0.0.1:5103")
    parser.add_argument("--space-id", required=True)
    parser.add_argument("--username", required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--budget-ledger", type=Path, required=True)
    parser.add_argument("--sample-ids", nargs="+")
    args = parser.parse_args()
    if not args.allow_paid_calls:
        parser.error("Explicit --allow-paid-calls is required")
    value = evaluate(
        args.base_url,
        args.space_id,
        args.username,
        os.environ["DEVPILOT_TEST_ACCOUNT_PASSWORD"],
        args.report,
        args.budget_ledger,
        sample_ids=args.sample_ids,
    )
    print(
        json.dumps(
            {"passed_pipeline": value["passed_pipeline"], "summary": value["summary"]},
            ensure_ascii=False,
        )
    )
