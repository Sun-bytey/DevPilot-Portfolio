from typing import Any


def excerpt(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[: limit - 3].decode("utf-8", errors="ignore") + "…"


def compact_report(report: dict[str, Any]) -> dict[str, Any]:
    compact = {key: report[key] for key in ("status", "citations", "evidence_ids") if key in report}
    if "summary" in report:
        compact["summary"] = excerpt(report["summary"], 360)
    for key in ("facts", "observed_facts", "hypotheses", "contradictions", "conflicts"):
        if key in report:
            compact[key] = [
                {
                    **item,
                    "text": excerpt(item["text"], 240),
                    **(
                        {"verification": excerpt(item["verification"], 144)}
                        if "verification" in item
                        else {}
                    ),
                }
                for item in report[key]
            ]
    for key in ("checks", "recommended_checks", "gaps", "missing_information"):
        if key in report:
            compact[key] = [excerpt(item, 144) for item in report[key]]
    return compact
