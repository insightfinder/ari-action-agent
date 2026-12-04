"""For any change (trigger or stop a build). Prepares the exact action and
stops: nothing here can change Jenkins, it only reads over REST and asks the
model once (no tools) which action and which parameter values the request
means. The model's answer is then checked in code against the job read
from Jenkins: parameter names and choices must be ones the job defines,
parameters it left out take the job's defaults, and a stop needs a build
number. See jenkins_agent.facts for why this is not opencode.

Emits a `pending_action` dict (id, action, job, parameters, build_number,
reasoning, jenkins_url, created_at) that becomes an A2A artifact (see
jenkins_agent/meta.py's `artifacts`) and has to come back in the
conversation history for a later confirmation to carry its exact fields
into `execute_action`."""

import uuid
from datetime import datetime, timezone

from common import llm_json
from common.capabilities_base import StepContext
from jenkins_agent.facts import ask, build_line, job_text

SYSTEM = (
    "You prepare, but never perform, one change to a Jenkins job: trigger a build or stop a running "
    "build. From the request and the job facts, reply with ONLY a JSON object: "
    '{"action": "trigger_build" | "stop_build", "parameters": {"<name>": "<value>"}, '
    '"build_number": <int or null>, "reasoning": "<one short line per choice>"}. '
    "For a trigger, set the parameters the request asks for, using only names the job defines and, "
    "for a choice parameter, only one of its choices; leave out the rest (their defaults apply). "
    "For a stop, give the build number the request means; if it means 'the running build' and "
    "exactly one is running, use that one. Never invent a parameter or a build."
)


def _fail(message: str) -> RuntimeError:
    return RuntimeError(f"propose_action: {message}")


async def _identical_builds(ctx: StepContext, job: str, parameters: dict) -> list[dict]:
    """A running or queued build with these exact parameters. On 2026-12-04 a
    second identical trigger was proposed and approved, and only then
    reported as not started; checking here spares the approval. Best
    effort: execute_action checks again before it sends anything."""
    try:
        return await ctx.tool("jenkins_matching_builds")(ctx.config["jenkins"], job, parameters)
    except Exception:
        return []


async def run(ctx: StepContext) -> dict:
    resolved = ctx.results.get("resolve_target") or {}
    job = resolved.get("job")
    if not job:
        raise _fail("no single Jenkins job was identified, so nothing was proposed. " + (resolved.get("resolution") or ""))

    detail = await ctx.tool("jenkins_job_detail")(ctx.config["jenkins"], job)
    running = [b for b in detail["builds"] if b.get("building")]
    facts = job_text(detail) + "\nRunning builds now: " + (", ".join(build_line(b) for b in running) or "none")
    if resolved.get("build_number") is not None:
        facts += f"\nBuild number named in the request: {resolved['build_number']}"

    reply = await ask(ctx, SYSTEM, f"Request: {ctx.prompt}\n\nFacts:\n{facts}")
    try:
        proposal = llm_json.extract(reply)
    except RuntimeError as exc:
        raise _fail(f"the model did not return a proposal ({exc})") from None

    action = proposal.get("action")
    parameters: dict = {}
    build_number = None
    if action == "trigger_build":
        defined = {p["name"]: p for p in detail["parameters"]}
        asked = proposal.get("parameters") or {}
        unknown = sorted(set(asked) - set(defined))
        if unknown:
            raise _fail(
                f"{job} has no parameter(s) {', '.join(unknown)}; it defines {', '.join(defined) or 'none'}"
            )
        for name, p in defined.items():
            value = asked.get(name, p.get("default"))
            if p.get("choices") and value is not None and str(value) not in map(str, p["choices"]):
                raise _fail(f"{value!r} is not a choice of {name} ({', '.join(map(str, p['choices']))})")
            if value is not None:
                parameters[name] = value
        if detail.get("buildable") is False:
            raise _fail(f"{job} is disabled or not buildable")
        duplicates = await _identical_builds(ctx, job, parameters)
        if duplicates:
            where = ", ".join(
                f"build #{d['number']} is running" if d["where"] == "running" else f"queue item {d['queue_id']} is waiting"
                for d in duplicates
            )
            return {
                "pending_action": None,
                "requires_approval": False,
                "outcome": f"Nothing was proposed: {where} with exactly these parameters "
                f"({', '.join(f'{k}={v}' for k, v in parameters.items())}). Stop it first or change a parameter "
                "to run another one.",
            }
    elif action == "stop_build":
        build_number = proposal.get("build_number") or resolved.get("build_number")
        if build_number is None and len(running) == 1:
            build_number = running[0]["number"]
        if build_number is None:
            raise _fail(
                f"which build of {job} to stop is unclear; running now: "
                + (", ".join(f"#{b['number']}" for b in running) or "none")
            )
        build_number = int(build_number)
    else:
        raise _fail(f"the request maps to no supported action (got {action!r}); only trigger and stop are possible")

    pending_action = {
        "id": str(uuid.uuid4()),
        "action": action,
        "job": job,
        "parameters": parameters,
        "build_number": build_number,
        "reasoning": proposal.get("reasoning", ""),
        "jenkins_url": ctx.config["jenkins"]["base_url"],
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    return {"pending_action": pending_action, "requires_approval": True}
