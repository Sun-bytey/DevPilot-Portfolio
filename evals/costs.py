"""Conservative preflight measurement; this estimate does not authorize a paid batch."""

from collections import Counter
from decimal import ROUND_CEILING, Decimal


def preflight_cost_report(records: list[dict], ledger: dict) -> dict:
    if ledger["stage"] != "S11C-preflight" or ledger["budget_cny"] != 1:
        raise ValueError("Expected the independent one-yuan preflight ledger")
    measured = {}
    signatures = []
    for row in records:
        attempts = [
            attempt
            for call in row["all_case_model_calls"]
            if call["provider"] == "deepseek"
            for attempt in call["attempts"]
        ]
        cost = Decimal(0)
        for attempt in attempts:
            usage = attempt["usage"]
            if usage["input_tokens"] is None or usage["output_tokens"] is None:
                raise ValueError(
                    "Unknown preflight usage; retain reservations and inspect manually"
                )
            signatures.append(
                (usage["input_tokens"], usage["output_tokens"], usage["cached_input_tokens"])
            )
            cost += (
                Decimal(usage["input_tokens"]) * 2 + Decimal(usage["output_tokens"]) * 8
            ) / 1_000_000
        measured.setdefault(row["config"]["name"], []).append(cost)
    requests = ledger["requests"]
    if any(row["status"] != "usage_recorded" for row in requests):
        raise ValueError("Preflight includes unresolved reservations")
    recorded = [
        (
            row["usage"]["prompt_tokens"],
            row["usage"]["completion_tokens"],
            row["usage"].get("prompt_cache_hit_tokens"),
        )
        for row in requests
    ]
    if Counter(signatures) != Counter(recorded):
        raise ValueError("Gateway usage and application attempts do not reconcile")
    maxima = {key: max(values) for key, values in measured.items()}
    counts = {
        "vector": 60,
        "hybrid": 60,
        "hybrid-rerank": 60,
        "single-agent": 21,
        "multi-agent": 24,
    }
    if set(maxima) != set(counts):
        raise ValueError("Every formal configuration requires development cost measurement")
    projected = sum((maxima[key] * count for key, count in counts.items()), Decimal(0))
    with_margin = projected * Decimal("1.5")
    recommendation = with_margin.to_integral_value(rounding=ROUND_CEILING)
    return {
        "phase": "S11C development preflight; not heldout quality evidence",
        "preflight_recorded_cases": len(records),
        "gateway_requests": len(requests),
        "gateway_and_application_usage_multiset_equal": True,
        "correlation_limit": (
            "Gateway response headers provide no request ID; usage reconciled as a multiset, "
            "not a fabricated per-request ID join."
        ),
        "preflight_conservative_cost_cny": str(
            sum((Decimal(str(row["estimated_peak_cost_cny"])) for row in requests), Decimal(0))
        ),
        "sampled_peak_all_miss_max_per_case_cny": {
            key: str(value) for key, value in maxima.items()
        },
        "formal_raw_slots": 228,
        "formal_not_applicable_slots": 3,
        "formal_applicable_counts": counts,
        "projection_cny": str(projected),
        "planning_margin": "50%",
        "projection_with_margin_cny": str(with_margin),
        "recommended_separate_formal_cap_cny": str(recommendation),
        "formal_authorization": "pending; preflight authorization cannot be reused",
        "limitations": (
            "Two development samples per configuration, not a guaranteed upper bound. "
            "Includes measured retrieval-probe overhead; task paths may cost more. "
            "Hard cap must stop before overspend. Peak all-miss estimate is not a supplier invoice."
        ),
    }
