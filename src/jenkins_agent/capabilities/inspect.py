"""Answers a question about Jenkins state from facts read over REST: the
resolved job's details and recent builds (and the named build, when there
is one), what is running and queued right now, and, when no single job is
in question, the job overview (counts per folder, failing jobs). One model
call turns those facts into the answer; it gets no tools, so it can state
only what was read. See jenkins_agent.facts for why this is not opencode."""

from common.capabilities_base import StepContext
from jenkins_agent.activity import activity_facts
from jenkins_agent.facts import ask, build_line, build_number_in
from jenkins_agent.job_index import load_index, overview_text

SYSTEM = (
    "You answer a question about a Jenkins instance using only the facts given, which were read from "
    "the Jenkins REST API just now. Answer the question directly and concisely. Use the numbers and "
    "names exactly as given; never estimate, count differently, or add anything the facts do not "
    "contain. If the facts do not answer the question, say what is missing."
)


async def run(ctx: StepContext) -> dict:
    resolved = ctx.results.get("resolve_target") or {}
    job = resolved.get("job")
    facts = []

    if job:
        facts.append(resolved.get("resolution") or f"Job: {job}")
        number = resolved.get("build_number") or build_number_in(ctx.prompt)
        if number is not None:
            try:
                build = await ctx.tool("jenkins_build_detail")(ctx.config["jenkins"], job, number, log_tail_bytes=4000)
                facts.append(f"Build named in the request: {build_line(build)}")
                if build.get("causes"):
                    facts.append("Started because: " + "; ".join(build["causes"]))
            except ValueError as exc:
                facts.append(str(exc))
    else:
        if resolved.get("resolution"):
            facts.append(resolved["resolution"])
        index = await load_index(ctx)
        facts.append(overview_text(index) if index is not None else "The Jenkins job list could not be read.")

    activity = await activity_facts(ctx)
    if activity:
        facts.append(activity.strip())

    answer = await ask(ctx, SYSTEM, f"Question: {ctx.prompt}\n\nFacts:\n" + "\n\n".join(facts))
    return {"findings": answer.strip()}
