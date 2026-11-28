"""Explicit isolated-only process fault harness; exits without Python cleanup."""

import asyncio
import os
import sys
from pathlib import Path
from uuid import UUID

from sqlalchemy.engine import make_url
from support import FixtureAgent, FixtureEmbedding

from devpilot.config import get_settings
from devpilot.runs.runner import execute_rag


async def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from backend.tests.mcp_support import direct_mcp

    from devpilot.mcp import client

    client.connect = direct_mcp
    settings = get_settings()
    schema = make_url(settings.database_url.get_secret_value()).query.get("options", "")
    if not any(prefix in schema for prefix in ("s01_test_", "s09_fault_", "s09_browser_")):
        raise RuntimeError("Fault injection requires an isolated test schema")
    fault = os.environ.get("S09_FAULT", "none")
    if fault == "before_interrupt":
        from devpilot.agent import graph

        def die(state):
            os._exit(86)

        graph.wait_approval = die
    elif fault == "after_interrupt":
        from devpilot.runs import approvals

        async def die(*args):
            os._exit(86)

        approvals.publish_pending = die
    elif fault == "before_issue_commit":
        from devpilot.runs import events

        original = events.append_event

        def before(session, run, kind, payload, **kwargs):
            if kind == "issue.created":
                os._exit(86)
            original(session, run, kind, payload, **kwargs)

        events.append_event = before
    elif fault == "after_issue_commit":
        from devpilot.issues import service

        original = service.create_from_approval

        async def after(*args):
            result = await original(*args)
            os._exit(86)
            return result

        service.create_from_approval = after
    elif fault == "after_tool_observation":
        from devpilot.agent import graph

        original = graph.invoke

        async def after(context, call):
            result = await original(context, call)
            os._exit(86)
            return result

        graph.invoke = after
    model = FixtureAgent(settings)
    if fault == "during_model":

        async def die(*args, **kwargs):
            os._exit(86)

        model.complete = die
    await execute_rag(
        UUID(sys.argv[1]), int(sys.argv[2]), settings, FixtureEmbedding(settings), model
    )


asyncio.run(
    main(),
    loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else asyncio.new_event_loop,
)
