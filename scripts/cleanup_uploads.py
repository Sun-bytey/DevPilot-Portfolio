"""List upload orphans older than 24 hours; delete only with --apply."""

import argparse
import asyncio
import json
import sys

from devpilot.config import get_settings
from devpilot.db import create_engine, create_session_factory
from devpilot.knowledge.models import DocumentVersion
from devpilot.knowledge.storage import FileStorage
from sqlalchemy import select


async def cleanup(apply: bool) -> None:
    settings = get_settings()
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            referenced = set(await session.scalars(select(DocumentVersion.object_key)))
        candidates = await asyncio.to_thread(
            FileStorage(settings).cleanup, referenced, apply=apply
        )
        print(
            json.dumps(
                {
                    "mode": "apply" if apply else "dry-run",
                    "older_than_hours": 24,
                    "objects": candidates,
                }
            )
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    arguments = parser.parse_args()
    asyncio.run(
        cleanup(arguments.apply),
        loop_factory=asyncio.SelectorEventLoop
        if sys.platform == "win32"
        else asyncio.new_event_loop,
    )
