"""Builds the change. The test suite is left to the pull request's own CI: on
a large repository it outlasts this step, and it reports failures the branch
already had."""

from dataclasses import replace

from ari_oncall_agent.capabilities import verify as shared_verify
from common.capabilities_base import StepContext

from ..conventions import BUILD_CHECKS


async def run(ctx: StepContext) -> dict:
    check = BUILD_CHECKS.get(ctx.results["triage"]["kind"])
    if ctx.results["generate_change"]["status"] != "changed":
        return {"status": "skipped"}
    if not check:
        return {"status": "skipped", "build": {"status": "skipped"}}
    instruction = (
        f"A dependency version was changed in {ctx.results['triage']['manifest']}. Check that the project still "
        f"builds: {check}. Do not run the test suite and do not edit any file. If a dependency cannot be resolved "
        "because it is an internal artifact, look for the matching file vendored in this repository, install it into "
        "the local cache and try again. Run at most three build commands. End your response with a line reading exactly 'RESULT: PASS' if the build "
        "succeeded, or 'RESULT: FAIL' otherwise, followed by the failure output."
    )
    result = await shared_verify.run(replace(ctx, params={"instruction": instruction}))
    return {**result, "build": {"status": result["status"]}}
