"""Lists the whole Jenkins job tree over REST before the model starts, writes
it to JOB_INDEX_FILE in the workspace, and names any job whose name appears
in the request.

The Jenkins MCP plugin has no search by name, and a model walking folders one
getJobs call at a time gives up early or takes minutes: on 2026-12-03 it
checked part of CI_Pipelines, skipped Kservectl and reported that
For-ARI-Jenkins-Agent-Testing-Do-Nothing did not exist, and when the planner
sent a request straight to inspect without resolve_target, inspect spent
374 s on 49 getJobs calls."""

import os
from collections import Counter

import structlog

from common.capabilities_base import StepContext

logger = structlog.get_logger()

JOB_INDEX_FILE = "jenkins-jobs.txt"
_MAX_NAMED_MATCHES = 10


async def job_index_hint(ctx: StepContext) -> str:
    """Instruction text pointing the model at the index, or "" when the
    index cannot be built; the caller then proceeds as before."""
    try:
        index = await ctx.tool("jenkins_list_jobs")(ctx.config["jenkins"])
    except Exception as exc:
        logger.warning(
            "jenkins_job_index_failed",
            request_id=ctx.request_id,
            capability=ctx.capability,
            error=f"{type(exc).__name__}: {exc}",
        )
        return ""

    lines = [f"{job['full_name']}\t{job['kind']}" for job in index]
    with open(os.path.join(ctx.workspace, JOB_INDEX_FILE), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")

    matches = ctx.tool("jenkins_jobs_named_in")(index, ctx.prompt)[:_MAX_NAMED_MATCHES]
    logger.info(
        "jenkins_job_index",
        request_id=ctx.request_id,
        capability=ctx.capability,
        jobs=len(index),
        named_matches=len(matches),
    )

    folders = sum(1 for job in index if job.get("container"))
    per_top = Counter(
        job["full_name"].split("/", 1)[0] if "/" in job["full_name"] else "(top level)"
        for job in index
        if not job.get("container")
    )
    hint = (
        f"\n\nA complete list of everything this account can see, {len(index)} entries ("
        f"{len(index) - folders} jobs and {folders} folders or other containers), one full name "
        f"per line followed by its type, is in the file {JOB_INDEX_FILE} in your working directory. "
        "Count only the jobs when asked how many jobs there are, and make every total you report "
        "equal the sum of its parts. "
        "Search it with grep (case-insensitive) to find a job by name before walking folders with "
        "getJobs, and only say a job does not exist after that file has no match."
        "\nJobs per top-level folder, counted from that list (use these numbers rather than counting "
        "yourself): "
        + ", ".join(f"{name}: {count}" for name, count in sorted(per_top.items()))
        + "."
    )
    if matches:
        hint += "\nJobs whose names appear in the request:\n" + "\n".join(
            f"- {job['full_name']} ({job['kind']})" for job in matches
        )
    return hint
