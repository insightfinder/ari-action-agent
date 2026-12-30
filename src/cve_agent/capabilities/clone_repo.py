import asyncio
import os
import shutil
from dataclasses import replace

from ari_oncall_agent.capabilities import clone_repo as shared_clone
from common.capabilities_base import StepContext, StepRefused

from ..groups import current_index, per_group
from ..request import parse_request
from .triage import nothing_to_fix


@per_group
async def run(ctx: StepContext) -> dict:
    if nothing_to_fix(ctx):
        return {"status": "skipped"}
    branch = parse_request(ctx.config).branch
    workspace, index = ctx.workspace, current_index(ctx.results)
    if index:
        # A fresh checkout for each group, so that no pull request carries another's edit.
        done = (ctx.results.get("clone_repo") or {}).get("cloned_path")
        if done:
            await asyncio.to_thread(shutil.rmtree, done, True)
        workspace = os.path.join(workspace, f"group-{index + 1}")
        await asyncio.to_thread(shutil.rmtree, workspace, True)
    result = await shared_clone.run(replace(ctx, params={"ref": branch}, workspace=workspace))
    # The shared cache falls back to the default branch when a ref does not
    # exist. Patching another branch than the finding's is never right.
    if result["ref"] != branch:
        raise StepRefused(f"branch {branch!r} does not exist in {ctx.config['repo']['url']}")
    return result
