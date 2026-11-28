import asyncio
import sys

from devpilot.agent.checkpoints import initialize_checkpoints
from devpilot.config import get_settings

if __name__ == "__main__":
    asyncio.run(
        initialize_checkpoints(get_settings()),
        loop_factory=asyncio.SelectorEventLoop
        if sys.platform == "win32"
        else asyncio.new_event_loop,
    )
    print("PostgreSQL checkpoints initialized")
