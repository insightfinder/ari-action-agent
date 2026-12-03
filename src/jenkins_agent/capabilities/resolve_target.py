"""Turns the user's words into a concrete Jenkins job/build. Always the
first opencode call of a request that touches Jenkins at all, so it's
also the one that writes this request's opencode.json (mirroring
ari_oncall_agent's clone_repo — there's no clone step here, so this is
where that setup naturally lands instead).

Before the model starts, the whole job tree is listed over REST and written
to JOB_INDEX_FILE in the workspace, and any job whose name appears in the
request is named in the instruction. The Jenkins MCP plugin has no search by
name, and a model walking folders one getJobs call at a time gives up early:
on 2026-12-03 it checked part of CI_Pipelines, skipped Kservectl and
reported that For-ARI-Jenkins-Agent-Testing-Do-Nothing did not exist."""

import os

import structlog

from common.capabilities_base import StepContext
from jenkins_agent.timefmt import humanize, with_time_rule

logger = structlog.get_logger()

JOB_INDEX_FILE = "jenkins-jobs.txt"
_MAX_NAMED_MATCHES = 10


async def _job_index_hint(ctx: StepContext) -> str:
    try:
        index = await ctx.tool("jenkins_list_jobs")(ctx.config["jenkins"])
    except Exception as exc:
        logger.warning("jenkins_job_index_failed", request_id=ctx.request_id, error=f"{type(exc).__name__}: {exc}")
        return ""

    lines = [f"{job['full_name']}\t{job['kind']}" for job in index]
    with open(os.path.join(ctx.workspace, JOB_INDEX_FILE), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")

    matches = ctx.tool("jenkins_jobs_named_in")(index, ctx.prompt)[:_MAX_NAMED_MATCHES]
    logger.info("jenkins_job_index", request_id=ctx.request_id, jobs=len(index), named_matches=len(matches))

    hint = (
        f"\n\nA complete list of the {len(index)} jobs and folders this account can see, one full name "
        f"per line followed by its type, is in the file {JOB_INDEX_FILE} in your working directory. "
        "Search it with grep (case-insensitive) to find a job by name before walking folders with "
        "getJobs, and only say a job does not exist after that file has no match."
    )
    if matches:
        hint += "\nJobs whose names appear in the request:\n" + "\n".join(
            f"- {job['full_name']} ({job['kind']})" for job in matches
        )
    return hint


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
    instruction += await _job_index_hint(ctx)
    result = await opencode(ctx, with_time_rule(instruction))
    return {"resolution": humanize(result["text"]), "trace": result["trace"]}
