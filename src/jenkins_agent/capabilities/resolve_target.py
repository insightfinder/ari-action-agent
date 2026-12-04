"""Turns the user's words into a concrete Jenkins job and, if one is named,
a build number. Read over REST, no opencode (see jenkins_agent.facts for
why): the job tree is listed in code, a job whose name appears in the
request is taken directly, and the model is asked only when no single job
is named; its pick must be a job that exists. The chosen job's details are
read over REST and handed to the following steps."""

import structlog

from common import llm_json
from common.capabilities_base import StepContext
from jenkins_agent.facts import ask, build_number_in, job_text
from jenkins_agent.job_index import job_list_text, jobs_only, load_index

logger = structlog.get_logger()

_PICK_SYSTEM = (
    "You map a request about Jenkins to one job from a list. Reply with ONLY a JSON object: "
    '{"job": "<full name exactly as listed, or null>", "candidates": ["<full name>", ...], '
    '"reason": "<one sentence>"}. Choose a job only when the request clearly refers to it; '
    "otherwise set job to null and list up to five likely candidates. Never invent a name."
)


async def run(ctx: StepContext) -> dict:
    index = await load_index(ctx)
    if index is None:
        return {"resolution": "The Jenkins job list could not be read, so no job was resolved.", "job": None, "build_number": None}

    jobs = jobs_only(index)
    names = {j["full_name"] for j in jobs}
    build_number = build_number_in(ctx.prompt)
    named = ctx.tool("jenkins_jobs_named_in")(jobs, ctx.prompt)

    job, candidates, how = None, [], ""
    if len(named) == 1 or (len(named) > 1 and len(named[0]["name"]) > len(named[1]["name"])
                           and named[1]["name"].lower() in named[0]["name"].lower()):
        job, how = named[0]["full_name"], "its name appears in the request"
    else:
        listed = named if named else jobs
        reply = await ask(
            ctx,
            _PICK_SYSTEM,
            f"Request: {ctx.prompt}\n\n" + job_list_text([{**j, "container": False} for j in listed]),
        )
        try:
            picked = llm_json.extract(reply)
        except (RuntimeError, ValueError):
            picked = {}
        if picked.get("job") in names:
            job, how = picked["job"], f"chosen by the model: {picked.get('reason') or 'no reason given'}"
        candidates = [c for c in picked.get("candidates") or [] if c in names][:5] or [j["full_name"] for j in named[:5]]

    logger.info("jenkins_resolved", request_id=ctx.request_id, job=job, build=build_number, candidates=len(candidates))
    if not job:
        text = "No single Jenkins job could be identified from the request."
        if candidates:
            text += " Likely candidates: " + ", ".join(candidates) + "."
        return {"resolution": text, "job": None, "build_number": build_number, "candidates": candidates}

    detail = await ctx.tool("jenkins_job_detail")(ctx.config["jenkins"], job)
    text = f"Resolved job: {job} ({how})."
    if build_number is not None:
        text += f" Build named in the request: #{build_number}."
    return {"resolution": text + "\n" + job_text(detail), "job": job, "build_number": build_number}
