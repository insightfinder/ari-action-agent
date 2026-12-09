"""Only for a failure. Reads the build over REST: its result, causes, failed
tests, and the last 40 KB of its console log (a full log can be hundreds of
megabytes and is mostly noise), then asks the model once for the cause with
evidence. The build is the one named in the request, or the job's last
failed build. See jenkins_agent.facts for why this is not opencode."""

from common.capabilities_base import StepContext
from jenkins_agent.facts import ask, build_number_in, build_text

SYSTEM = (
    "You diagnose a failed Jenkins build from facts read from the Jenkins REST API: its result, test "
    "report and the end of its console log. Reply with a concise diagnosis: the failing stage or step, "
    "the first real error line quoted exactly (exception, assertion, failed test or command error), and "
    "the cause. Use only what the facts show; if the log tail does not contain the error, say so and "
    "say what to look at next. No preamble."
)


async def run(ctx: StepContext) -> dict:
    resolved = ctx.results.get("resolve_target") or {}
    job = resolved.get("job")
    if not job:
        return {"cause": "No single Jenkins job was identified, so no build was diagnosed. "
                + (resolved.get("resolution") or "")}

    number = resolved.get("build_number") or build_number_in(ctx.prompt) or "lastFailedBuild"
    try:
        build = await ctx.tool("jenkins_build_detail")(ctx.config["jenkins"], job, number)
    except ValueError as exc:
        return {"cause": f"No build to diagnose: {exc}."}

    facts = build_text(job, build)
    cause = await ask(ctx, SYSTEM, f"Request: {ctx.prompt}\n\nFacts:\n{facts}")
    return {"cause": cause.strip(), "build_number": build.get("number"), "result": build.get("result")}
