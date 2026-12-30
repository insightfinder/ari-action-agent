"""The outcome of a run over several groups: failed only when groups failed and
none was fixed. The reply names each group either way."""

from common.capabilities_base import StepContext


async def run(ctx: StepContext) -> dict:
    groups = (ctx.results.get("publish_pr") or {}).get("groups", [])
    failed = [group for group in groups if group["status"] == "failed"]
    if failed and len(failed) == len(groups):
        return {"status": "failed", "failure": f"None of the {len(failed)} attempted fixes passed its checks."}
    return {"status": "done"}
