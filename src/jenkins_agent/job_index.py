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
from datetime import datetime, timezone

import structlog

from common.capabilities_base import StepContext

logger = structlog.get_logger()

JOB_INDEX_FILE = "jenkins-jobs.txt"
_MAX_NAMED_MATCHES = 10
_MAX_NOT_SUCCESSFUL = 40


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
    hint += _not_successful(index)
    return hint


def _when(millis) -> str:
    return datetime.fromtimestamp(millis / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _not_successful(index: list[dict]) -> str:
    """Every job whose latest completed build did not succeed, read in the
    same REST pass as the index. On 2026-12-04 "which jobs failed recently?"
    sent the model through 50+ tool calls for 5 minutes, drove opencode to
    2 GB of memory, and named 7 jobs on one run and 2 on the next."""
    jobs = [j for j in index if not j.get("container")]
    bad = sorted(
        (j for j in jobs if j.get("last_result") and j["last_result"] != "SUCCESS" and j.get("last_time")),
        key=lambda j: -j["last_time"],
    )
    never = sum(1 for j in jobs if not j.get("last_result"))
    text = (
        f"\nLatest completed build of every job, read from the REST API with the list above (authoritative "
        f"for questions about which jobs are failing or failed recently; use it instead of opening jobs one "
        f"by one): {len(jobs) - len(bad) - never} SUCCESS, {len(bad)} not SUCCESS, {never} with no "
        "completed build. The ones not SUCCESS, newest first:"
    )
    if not bad:
        return text + " none."
    listed = bad[:_MAX_NOT_SUCCESSFUL]
    text += "\n" + "\n".join(
        f"- {j['full_name']} #{j['last_number']}: {j['last_result']} at {_when(j['last_time'])}" for j in listed
    )
    if len(bad) > len(listed):
        text += f"\n- ... and {len(bad) - len(listed)} older ones"
    return text
