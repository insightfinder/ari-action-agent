"""Gathers whatever the question needs about the resolved target — status,
parameters, history, queue position, node — using the Jenkins MCP tools.
LLM-driven tool use, not a fixed fetch list, same philosophy as the oncall
agent's own `generate_change` (investigates as needed, not a fixed
read list).

`write_config` is called again here (not just once by resolve_target) as
a belt-and-suspenders guard: this agent has no state between requests, so
if the planner ever schedules `inspect` without `resolve_target` having
run first in the same plan, there would otherwise be no opencode.json on
disk yet at all. For the same reason it builds the job index itself when
no resolve_target result exists, so a plan that skips resolve_target does
not fall back to walking folders one getJobs call at a time."""

from common.capabilities_base import StepContext
from jenkins_agent.activity import activity_facts
from jenkins_agent.job_index import job_index_hint
from jenkins_agent.timefmt import humanize, with_time_rule


async def run(ctx: StepContext) -> dict:
    write_config = ctx.tool("opencode_config")
    opencode = ctx.tool("opencode")

    write_config(ctx.workspace, ctx.config["llm"], ctx.config["jenkins"])
    target = ctx.results.get("resolve_target", {}).get("resolution")

    instruction = ctx.params.get("instruction") or (
        "Gather whatever this question needs about the resolved Jenkins target, using "
        "the Jenkins MCP tools — status, parameters, build history, queue position, which "
        "node it ran on, whatever is actually relevant to the question. Report findings "
        "plainly; don't just restate raw tool output verbatim.\n\n"
        + (f"Resolved target: {target}\n\n" if target else "")
        + f"Request: {ctx.prompt}"
    )
    if not target:
        instruction += await job_index_hint(ctx)
    instruction += await activity_facts(ctx)
    result = await opencode(ctx, with_time_rule(instruction))
    return {"findings": humanize(result["text"]), "trace": result["trace"]}
