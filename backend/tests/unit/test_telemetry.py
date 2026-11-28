from datetime import UTC, datetime, timedelta
from uuid import uuid4

from devpilot.llm.models import ModelCall
from devpilot.runs.models import RunEvent, ToolObservation
from devpilot.runs.telemetry import present_call, summarize, tool_traces


def test_tool_retries_replays_and_incomplete_calls_keep_actual_status():
    start = datetime.now(UTC)

    def event(kind, cid="multi:analysis:0:test", **extra):
        return RunEvent(
            type=kind,
            payload={"call_id": cid, "name": "get_issue", **extra},
            created_at=start + timedelta(seconds=2 if kind == "tool_completed" else 0),
        )

    saved = ToolObservation(
        call_id="multi:analysis:0:test",
        name="get_issue",
        arguments={"issue_id": "private-fixture"},
        result={"ok": False, "error": {"code": "TOOL_TIMEOUT"}},
    )
    events = [
        event("tool_started"),
        event("tool_retry"),
        event("tool_completed", ok=False, error_code="TOOL_TIMEOUT"),
        event("tool_completed", replayed=True),
        event("tool_started", cid="unfinished"),
    ]
    rows = tool_traces(events, [saved], hidden=False, status="failed")
    assert rows[0].retries == rows[0].replays == 1
    assert rows[0].status == "failed" and rows[0].duration_ms == 2000
    assert rows[0].specialist == "analysis" and rows[0].error_code == "TOOL_TIMEOUT"
    assert rows[1].status == "interrupted" and rows[1].duration_ms is None
    hidden = tool_traces(events, [saved], hidden=True, status="failed")
    assert all(row.arguments is None and row.result is None for row in hidden)


def test_unfinalized_legacy_call_is_unknown_and_keeps_saved_usage():
    call = ModelCall(
        id=uuid4(),
        purpose="rag_answer",
        model="legacy",
        status="running",
        usage={"input_tokens": 10, "output_tokens": 2},
        created_at=datetime.now(UTC),
    )
    item = present_call(call, finished=True)
    summary = summarize([item])
    assert item.status == "unfinalized" and item.unknown_reason == "LEGACY_METERING"
    assert summary.cost_estimate is None and summary.recorded_attempts == 0
    assert summary.known_input_tokens == 10 and summary.known_output_tokens == 2
