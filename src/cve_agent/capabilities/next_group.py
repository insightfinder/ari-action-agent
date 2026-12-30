"""Sends the run back to `triage` while groups remain (see groups.py)."""

from common.capabilities_base import StepContext

from ..groups import current_index, related_groups
from ..request import parse_request


async def run(ctx: StepContext) -> dict:
    following = current_index(ctx.results) + 1
    if following < len(related_groups(parse_request(ctx.config))):
        # The status the workflow's `on_failure: goto` acts on; nothing failed.
        return {"status": "inconclusive", "next": following}
    return {"status": "done", "next": following - 1}
