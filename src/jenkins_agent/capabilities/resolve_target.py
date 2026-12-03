"""Turns the user's words into a concrete Jenkins job/build. Always the
first opencode call of a request that touches Jenkins at all, so it's
also the one that writes this request's opencode.json (mirroring
ari_oncall_agent's clone_repo — there's no clone step here, so this is
where that setup naturally lands instead). The job index from
jenkins_agent.job_index is added to the instruction before the model
starts."""

from common.capabilities_base import StepContext
from jenkins_agent.job_index import JOB_INDEX_FILE, job_index_hint  # noqa: F401  (JOB_INDEX_FILE re-exported)
from jenkins_agent.timefmt import humanize, with_time_rule


async def run(ctx: StepContext) -> dict:
    write_config = ctx.tool("opencode_config")
    opencode = ctx.tool("opencode")

    write_config(ctx.workspace, ctx.config["llm"], ctx.config["jenkins"])

    instruction = ctx.params.get("instruction") or (
        "Resolve the following request to a concrete Jenkins job — and, if named or "
        "implied, a specific build — using the Jenkins MCP tools. Walk folders/multibranch "
        "projects as needed. Report the job's full name (including its folder path) and, "
        "if relevant, the build number. If genuinely ambiguous, list the top candidates "
        "ranked by likelihood with why each matches, rather than guessing. Do not trigger "
        "or stop anything.\n\n"
        f"{ctx.prompt}"
    )
    instruction += await job_index_hint(ctx)
    result = await opencode(ctx, with_time_rule(instruction))
    return {"resolution": humanize(result["text"]), "trace": result["trace"]}
