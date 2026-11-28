"""Coverage-only launcher; normal stdio contract tests use the production module entrypoint."""

import asyncio
import logging
import os
import sys

from coverage import Coverage

from devpilot.mcp import server

measurement = Coverage(
    config_file=False,
    source=["devpilot.mcp"],
    branch=True,
    concurrency=["thread", "greenlet"],
    data_file=os.environ["DEVPILOT_TEST_COVERAGE_FILE"],
    data_suffix=True,
)
measurement.start()
try:
    asyncio.run(
        server.main(),
        loop_factory=asyncio.SelectorEventLoop
        if sys.platform == "win32"
        else asyncio.new_event_loop,
    )
except Exception:
    logging.getLogger(__name__).error("mcp_server_stopped")
    raise SystemExit(2) from None
finally:
    measurement.stop()
    measurement.save()
