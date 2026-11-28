"""Explicit in-process transport double for existing deterministic business/fault tests."""

from contextlib import asynccontextmanager


class DirectPeer:
    def __init__(self, context):
        self.context = context

    async def invoke(self, call):
        from devpilot.agent.tools.registry import invoke

        previous = self.context.mcp_peer
        self.context.mcp_peer = None
        try:
            return await invoke(self.context, call)
        finally:
            self.context.mcp_peer = previous

    async def create_approved_issue(self):
        from devpilot.issues.service import create_from_approval
        from devpilot.runs.approvals import current_approval

        async with self.context.factory() as session:
            approval = await current_approval(session, self.context.run_id)
            assert approval is not None
        return await create_from_approval(self.context, str(approval.approval_group_id))


@asynccontextmanager
async def direct_mcp(context, *, write=False):
    yield DirectPeer(context)
