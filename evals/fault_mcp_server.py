"""Declared evaluation fixture: second and later real read executions time out."""

import asyncio
import sys

from devpilot.agent.tools import registry
from devpilot.mcp import server
from devpilot.mcp.context import READ_TOOLS
from devpilot.runs.models import ToolObservation
from sqlalchemy import func, select


async def main() -> None:
    execute = registry.execute

    async def delayed(context, name, args):
        if name in READ_TOOLS:
            async with context.factory() as session:
                previous = await session.scalar(
                    select(func.count())
                    .select_from(ToolObservation)
                    .where(
                        ToolObservation.run_id == context.run_id,
                        ToolObservation.name.in_(READ_TOOLS),
                    )
                )
            if previous:
                await asyncio.sleep(context.settings.agent_tool_timeout_seconds + 1)
        return await execute(context, name, args)

    registry.execute = delayed
    await server.main()


if __name__ == "__main__":
    asyncio.run(
        main(),
        loop_factory=asyncio.SelectorEventLoop
        if sys.platform == "win32"
        else asyncio.new_event_loop,
    )
