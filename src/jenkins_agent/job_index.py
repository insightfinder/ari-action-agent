"""The whole Jenkins job tree, read over REST in one breadth-first pass, and
the facts derived from it.

The Jenkins MCP plugin has no search by name, and a model walking folders one
getJobs call at a time gave up early or took minutes: on 2026-12-03 it
checked part of CI_Pipelines, skipped Kservectl and reported that
For-ARI-Jenkins-Agent-Testing-Do-Nothing did not exist."""

from collections import Counter

import structlog

from common.capabilities_base import StepContext
from jenkins_agent.facts import when

logger = structlog.get_logger()

_MAX_NOT_SUCCESSFUL = 40


async def load_index(ctx: StepContext) -> list[dict] | None:
    """Every job and folder the account can see, or None when the tree
    cannot be read; the caller then says so instead of guessing."""
    try:
        index = await ctx.tool("jenkins_list_jobs")(ctx.config["jenkins"])
    except Exception as exc:
        logger.warning(
            "jenkins_job_index_failed",
            request_id=ctx.request_id,
            capability=ctx.capability,
            error=f"{type(exc).__name__}: {exc}",
        )
        return None
    logger.info("jenkins_job_index", request_id=ctx.request_id, capability=ctx.capability, jobs=len(index))
    return index


def jobs_only(index: list[dict]) -> list[dict]:
    return [j for j in index if not j.get("container")]


def overview_text(index: list[dict]) -> str:
    """Counts per top-level folder and every job whose latest completed
    build did not succeed. On 2026-12-03/04 a model counting by itself
    reported 148 jobs while its own breakdown added up to 128, and named 7
    failing jobs on one run and 2 on the next."""
    jobs = jobs_only(index)
    folders = len(index) - len(jobs)
    per_top = Counter(j["full_name"].split("/", 1)[0] if "/" in j["full_name"] else "(top level)" for j in jobs)
    lines = [
        f"Jenkins has {len(jobs)} jobs in {folders} folders or other containers.",
        "Jobs per top-level folder: " + ", ".join(f"{name}: {n}" for name, n in sorted(per_top.items())) + ".",
    ]
    bad = sorted(
        (j for j in jobs if j.get("last_result") and j["last_result"] != "SUCCESS" and j.get("last_time")),
        key=lambda j: -j["last_time"],
    )
    never = sum(1 for j in jobs if not j.get("last_result"))
    lines.append(
        f"Latest completed build of every job: {len(jobs) - len(bad) - never} SUCCESS, {len(bad)} not SUCCESS, "
        f"{never} with no completed build. The ones not SUCCESS, newest first:"
    )
    lines += [f"- {j['full_name']} #{j['last_number']}: {j['last_result']} at {when(j['last_time'])}" for j in bad[:_MAX_NOT_SUCCESSFUL]]
    if not bad:
        lines.append("- none")
    elif len(bad) > _MAX_NOT_SUCCESSFUL:
        lines.append(f"- ... and {len(bad) - _MAX_NOT_SUCCESSFUL} older ones")
    return "\n".join(lines)


def job_list_text(index: list[dict]) -> str:
    return "All jobs (full name, type):\n" + "\n".join(f"- {j['full_name']} ({j['kind']})" for j in jobs_only(index))
