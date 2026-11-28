from statistics import mean


def strict_retrieval_metrics(
    labels: list[dict], hits: list[dict], sources: dict[str, dict]
) -> dict:
    if not labels:
        return {
            "label_count": 0,
            "matched_labels": 0,
            "first_rank": None,
            "recall_at_8": None,
            "reciprocal_rank_at_8": None,
        }

    def match(label, hit):
        source = sources.get(str(hit["version_id"]))
        if source is None or any(
            source.get(key) != label[key] for key in ("source_id", "filename", "product_version")
        ):
            return False
        return relevant(label, hit, {str(hit["version_id"]): source["filename"]})

    found = sum(any(match(label, hit) for hit in hits[:8]) for label in labels)
    first = next(
        (
            rank
            for rank, hit in enumerate(hits[:8], 1)
            if any(match(label, hit) for label in labels)
        ),
        None,
    )
    return {
        "label_count": len(labels),
        "matched_labels": found,
        "first_rank": first,
        "recall_at_8": found / len(labels),
        "reciprocal_rank_at_8": 1 / first if first else 0,
    }


def citation_metrics(run: dict, evidence: list[dict]) -> dict:
    labels = (run.get("result") or {}).get("citations", [])
    available = {item["label"]: item for item in run.get("evidence", [])}
    detail = {str(item["id"]): item for item in evidence}
    valid = sum(
        label in available
        and not available[label].get("source_unavailable")
        and detail.get(str(available[label]["id"]), {}).get("source") is not None
        and not detail[str(available[label]["id"])].get("source_unavailable")
        for label in labels
    )
    return {
        "provided": len(labels),
        "valid": valid,
        "rate": valid / len(labels) if labels else None,
    }


def formal_summary(
    records: list[dict], registration: dict, reviews: list[dict] | None = None
) -> dict:
    """Report fixed denominators and leave semantic scores unset until human confirmation."""
    from decimal import Decimal

    from evals.protocol import digest
    from evals.report import validate_review

    groups = []
    record_map = {item["case_key"]: item for item in records}
    if len(record_map) != len(records):
        raise ValueError("Duplicate case records")
    slots = {
        f"{slot['sample_id']}:{slot['config']}:{slot['repeat']}" for slot in registration["slots"]
    }
    samples = {sample["id"]: sample for sample in registration["samples"]}
    for row in records:
        if row["case_key"] not in slots or row["case_key"] != (
            f"{row['sample']['id']}:{row['config']['name']}:{row['repeat']}"
        ):
            raise ValueError("Case outside the registered matrix")
        if row["record_sha256"] != digest(
            {key: value for key, value in row.items() if key != "record_sha256"}
        ):
            raise ValueError("Case artifact changed")
        if row["config"] not in registration["configurations"]:
            raise ValueError("Case configuration changed")
        if row["sample"] != samples[row["sample"]["id"]]:
            raise ValueError("Case sample differs from frozen registration")
        if row["status"] not in {"recorded", "error", "not_applicable"}:
            raise ValueError("Invalid case status")
        if row["status"] == "not_applicable":
            task = next(
                (
                    task
                    for task in registration["protocol"]["tasks"]
                    if task["sample_id"] == row["sample"]["id"]
                ),
                None,
            )
            if task is None or row["config"]["agent_mode"] in task["applicable_modes"]:
                raise ValueError("Applicable case cannot be excluded")
    review_map = {item["case_key"]: item for item in reviews or []}
    if len(review_map) != len(reviews or []):
        raise ValueError("Duplicate human reviews")
    for key, review in review_map.items():
        if key not in record_map:
            raise ValueError("Human review has no recorded case")
        validate_review(review, record_map[key])
    for config in registration["configurations"]:
        for repeat in range(1, registration["repeats"] + 1):
            planned = [
                slot
                for slot in registration["slots"]
                if slot["config"] == config["name"] and slot["repeat"] == repeat
            ]
            if not planned:
                continue
            rows = [
                row
                for row in records
                if row["config"]["name"] == config["name"] and row["repeat"] == repeat
            ]
            complete = len(rows) == len(planned)
            applicable = [row for row in rows if row["status"] != "not_applicable"]
            supported = [
                row
                for row in applicable
                if row["sample"]["kind"] == "knowledge" and row["sample"]["relevant_sources"]
            ]
            retrieval = [row.get("retrieval", {}).get("cold", {}) for row in supported]
            references = [row.get("citation", {}) for row in applicable]
            supplied = sum(item.get("provided", 0) for item in references)
            valid = sum(item.get("valid", 0) for item in references)
            confirmed = [
                review_map[row["case_key"]]
                for row in applicable
                if row["case_key"] in review_map
                and review_map[row["case_key"]].get("status") == "confirmed"
            ]
            quality_ready = complete and len(confirmed) == len(applicable) and bool(applicable)
            answerable = [
                item for item in confirmed if item["kind"] == "knowledge" and item["answerable"]
            ]
            unknown = [
                item for item in confirmed if item["kind"] == "knowledge" and not item["answerable"]
            ]
            tasks = [item for item in confirmed if item["kind"] == "task"]
            assertions = [
                claim
                for item in confirmed
                for claim in item["assertions"]
                if claim["is_factual"] and claim["evidence_ids"]
            ]
            known_cost = sum(
                (
                    Decimal(row.get("cost", {}).get("known_cost_subtotal", "0"))
                    for row in applicable
                ),
                Decimal(0),
            )
            groups.append(
                {
                    "config": config["name"],
                    "repeat": repeat,
                    "registered": len(planned),
                    "recorded": len(rows),
                    "complete": complete,
                    "not_applicable": len(rows) - len(applicable),
                    "execution_errors": sum(row["status"] == "error" for row in applicable),
                    "pipeline_succeeded": sum(
                        row.get("run", {}).get("status") == "succeeded" for row in applicable
                    ),
                    "answerable_retrieval_denominator": len(supported),
                    "recall_at_8": mean(item.get("recall_at_8", 0) or 0 for item in retrieval)
                    if complete and retrieval
                    else None,
                    "mrr_at_8": mean(item.get("reciprocal_rank_at_8", 0) or 0 for item in retrieval)
                    if complete and retrieval
                    else None,
                    "citation_valid": valid,
                    "citation_provided": supplied,
                    "citation_validity": valid / supplied if complete and supplied else None,
                    "auto_contract_passed": sum(
                        row.get("contract", {}).get("passed") is True for row in applicable
                    ),
                    "auto_contract_denominator": sum(
                        row["sample"]["kind"] == "task" for row in applicable
                    ),
                    "human_confirmed": len(confirmed),
                    "human_required": len(applicable),
                    "human_quality_ready": quality_ready,
                    "citation_support_human": sum(
                        claim["supported"] is True for claim in assertions
                    )
                    / len(assertions)
                    if quality_ready and assertions
                    else None,
                    "citation_support_denominator": len(assertions) if quality_ready else None,
                    "answer_usability_human": sum(
                        item["answer_usable"] is True and item["no_critical_fabrication"]
                        for item in answerable
                    )
                    / len(answerable)
                    if quality_ready and answerable
                    else None,
                    "answerable_human_denominator": len(answerable) if quality_ready else None,
                    "unanswerable_human": sum(
                        item["abstention_correct"] is True and item["no_critical_fabrication"]
                        for item in unknown
                    )
                    / len(unknown)
                    if quality_ready and unknown
                    else None,
                    "unanswerable_human_denominator": len(unknown) if quality_ready else None,
                    "end_to_end_human": sum(
                        item["business_outcome_confirmed"] is True
                        and item["no_critical_fabrication"]
                        and record_map[item["case_key"]].get("contract", {}).get("passed") is True
                        for item in tasks
                    )
                    / len(tasks)
                    if quality_ready and tasks
                    else None,
                    "task_human_denominator": len(tasks) if quality_ready else None,
                    "known_cost_subtotal": format(known_cost, "f"),
                    "cost_unknown_cases": sum(
                        row.get("cost", {}).get("cost_estimate") is None for row in applicable
                    ),
                    "mean_execution_seconds": mean(
                        row["execution_seconds"]
                        for row in applicable
                        if row.get("execution_seconds") is not None
                    )
                    if any(row.get("execution_seconds") is not None for row in applicable)
                    else None,
                }
            )
    ranges = {}
    for config in registration["configurations"]:
        selected = [row for row in groups if row["config"] == config["name"]]
        ranges[config["name"]] = {}
        for metric in (
            "recall_at_8",
            "mrr_at_8",
            "citation_validity",
            "citation_support_human",
            "answer_usability_human",
            "unanswerable_human",
            "end_to_end_human",
        ):
            values = [row[metric] for row in selected if row[metric] is not None]
            ranges[config["name"]][metric] = (
                {
                    "rounds": values,
                    "mean": mean(values),
                    "min": min(values),
                    "max": max(values),
                }
                if registration["repeats"] == 3 and len(values) == 3
                else None
            )
    common = {
        task["sample_id"]
        for task in registration["protocol"]["tasks"]
        if set(task["applicable_modes"]) == {"single", "multi"}
    }
    paired = []
    for group in groups:
        config = next(
            item for item in registration["configurations"] if item["name"] == group["config"]
        )
        if config["kind"] != "task":
            continue
        planned = [
            slot
            for slot in registration["slots"]
            if slot["config"] == config["name"]
            and slot["repeat"] == group["repeat"]
            and slot["sample_id"] in common
        ]
        selected = [
            row
            for row in records
            if row["config"]["name"] == config["name"]
            and row["repeat"] == group["repeat"]
            and row["sample"]["id"] in common
        ]
        confirmed = [
            review_map[row["case_key"]]
            for row in selected
            if review_map.get(row["case_key"], {}).get("status") == "confirmed"
        ]
        ready = bool(planned) and len(selected) == len(planned) == len(confirmed)
        successes = sum(
            review["business_outcome_confirmed"]
            and review["no_critical_fabrication"]
            and record_map[review["case_key"]].get("contract", {}).get("passed") is True
            for review in confirmed
        )
        paired.append(
            {
                "config": config["name"],
                "repeat": group["repeat"],
                "registered": len(planned),
                "recorded": len(selected),
                "human_confirmed": len(confirmed),
                "end_to_end_human": successes / len(planned) if ready else None,
                "auto_contract_passed": sum(
                    row.get("contract", {}).get("passed") is True for row in selected
                ),
            }
        )
    return {
        "registration_sha256": registration["registration_sha256"],
        "registered_slots": len(registration["slots"]),
        "recorded_slots": len(records),
        "complete": len(records) == len(registration["slots"]),
        "groups": groups,
        "three_round_ranges": ranges,
        "paired_common_task_groups": paired,
        "semantic_status": "confirmed"
        if groups and all(row["human_quality_ready"] for row in groups)
        else "pending_human_review",
        "cache_policy": (
            "Cold generation; independent cold/warm retrieval probes. "
            "Provider cache usage is observed, not controlled."
        ),
        "paired_task_policy": (
            "The preregistered multi-only nested-delegation case must be excluded "
            "from paired comparisons; per-configuration task scores have different denominators."
        ),
    }


def relevant(label: dict, hit: dict, filenames: dict[str, str]) -> bool:
    if filenames.get(hit["version_id"]) != label["filename"]:
        return False
    spans = hit.get("source_spans") or [hit["locator"]]
    axis = "page" if label.get("page_start") else "line"
    start, end = label.get(axis + "_start"), label.get(axis + "_end")
    return any(
        span.get(axis + "_start") is not None
        and span[axis + "_start"] <= end
        and span[axis + "_end"] >= start
        for span in spans
    )


def retrieval_metrics(labels: list[dict], hits: list[dict], filenames: dict[str, str]) -> dict:
    if not labels:
        return {"recall_at_8": None, "reciprocal_rank_at_8": None}
    found = sum(any(relevant(label, hit, filenames) for hit in hits[:8]) for label in labels)
    first = next(
        (
            rank
            for rank, hit in enumerate(hits[:8], 1)
            if any(relevant(label, hit, filenames) for label in labels)
        ),
        None,
    )
    return {
        "recall_at_8": found / len(labels),
        "reciprocal_rank_at_8": 1 / first if first else 0,
    }


def summarize(cases: list[dict]) -> dict:
    output = {}
    for mode in ["vector", "hybrid", "hybrid_rerank"]:
        values = [case["retrieval"][mode] for case in cases if mode in case["retrieval"]]
        supported = [value for value in values if value["recall_at_8"] is not None]
        output[mode] = {
            "executed": len(values),
            "answerable_denominator": len(supported),
            "recall_at_8": mean(value["recall_at_8"] for value in supported) if supported else None,
            "mrr_at_8": mean(value["reciprocal_rank_at_8"] for value in supported)
            if supported
            else None,
            "degraded": sum(bool(value.get("warnings")) for value in values),
        }
    completed = [case for case in cases if case.get("run", {}).get("status") == "succeeded"]
    unknown = [
        case for case in cases if case["expected_business_outcome"] == "insufficient_evidence"
    ]
    output["generation"] = {
        "executed": len(cases),
        "succeeded": len(completed),
        "unanswerable_denominator": len(unknown),
        "insufficient_evidence": sum(
            (case.get("run", {}).get("result") or {}).get("status") == "insufficient_evidence"
            for case in unknown
        ),
        "citation_support_human_review": "not performed",
        "answer_usability_human_review": "not performed",
    }
    return output
