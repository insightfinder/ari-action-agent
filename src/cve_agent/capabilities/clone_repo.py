from dataclasses import replace

from ari_oncall_agent.capabilities import clone_repo as shared_clone
from common.capabilities_base import StepContext, StepRefused

from ..request import parse_request
from .triage import nothing_to_fix


async def run(ctx: StepContext) -> dict:
    if nothing_to_fix(ctx):
        return {"status": "skipped"}
    branch = parse_request(ctx.config).branch
    result = await shared_clone.run(replace(ctx, params={"ref": branch}))
    # The shared cache falls back to the default branch when a ref does not
    # exist. Patching another branch than the finding's is never right.
    if result["ref"] != branch:
        raise StepRefused(f"branch {branch!r} does not exist in {ctx.config['repo']['url']}")
    return result
