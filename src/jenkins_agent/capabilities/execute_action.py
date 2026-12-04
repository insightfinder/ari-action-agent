"""The only capability allowed to trigger or stop a real Jenkins build.
Two independent layers make this safe, not one:

1. Structural, in the tool registry / opencode permissions: only this
   capability runs as "ari-jenkins-act" (tools/opencode_cli.py), the only
   opencode agent with mutating `jenkins_*` MCP tools enabled at all.
2. Structural, in this module's own code: refuses to run at all unless
   `ctx.params` carries a concrete, non-stale confirmed action
   (`_require_confirmed_action`) and `ctx.confirmed` is set, which only
   a2a_server/executor.py's structured `confirm_pending_action` resume
   does. A bare "yes, go ahead" executes nothing, for either action.

Both actions go through direct REST calls (tools/jenkins_rest.py), with no
model in the loop: once a proposal is approved its job and parameters are
fixed, and on 2026-12-04 the opencode run that used to trigger the build
intermittently stalled for minutes before calling triggerBuild.

Mutations are never retried automatically by the engine (see each
capability's `retry.max_attempts: 1` in configs/jenkins/capabilities.yaml)
— a timed-out trigger may well have already succeeded, and a duplicate
build is far worse than surfacing the timeout to the user.
"""

import asyncio
from datetime import datetime, timezone

import structlog

from common.capabilities_base import StepContext

logger = structlog.get_logger()

# How long to let a trigger whose response was lost show up in the Jenkins
# queue before looking for it.
LANDING_WAIT_SECONDS = 5.0

_MAX_PROPOSAL_AGE_SECONDS = 30 * 60  # "yes" long after the discussion moved on re-proposes, doesn't fire


def _build_number(raw: object) -> int | None:
    if raw is None:
        return None
    try:
        number = float(raw)
    except (TypeError, ValueError):
        raise RuntimeError(f"execute_action: build_number is not a number: {raw!r}") from None
    if number != int(number):
        raise RuntimeError(f"execute_action: build_number is not a whole number: {raw!r}")
    return int(number)


def _require_confirmed_action(ctx: StepContext) -> dict:
    action = ctx.params.get("action")
    job = ctx.params.get("job")
    if not action or not job:
        raise RuntimeError(
            "execute_action: no confirmed pending_action in this request's params. A bare "
            "confirmation with nothing concrete behind it is not an instruction to act — the "
            "planner must carry the exact action/job/parameters from a prior "
            "propose_action's pending_action (in conversation history) into this step's "
            "params. If there's nothing concrete to confirm, this step should never have "
            "been scheduled."
        )
    created_at = ctx.params.get("created_at")
    if created_at:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(created_at)
        if age.total_seconds() > _MAX_PROPOSAL_AGE_SECONDS:
            raise RuntimeError(
                f"execute_action: the confirmed proposal is {age} old (created {created_at}) "
                "— too stale to act on without re-proposing. Ask the user to request the "
                "action again."
            )
    return {
        "action": action,
        "job": job,
        "parameters": ctx.params.get("parameters") or {},
        "build_number": _build_number(ctx.params.get("build_number")),
    }


async def run(ctx: StepContext) -> dict:
    confirmed = _require_confirmed_action(ctx)
    jenkins = ctx.config["jenkins"]

    if not ctx.confirmed:
        raise RuntimeError(
            f"execute_action: {confirmed['action']} requires the structured "
            "confirm_pending_action flow (a follow-up message/send confirming this task's "
            "pending_action id), not a conversational reply. Propose it again and confirm "
            "via that flow."
        )

    if confirmed["action"] == "stop_build":
        if confirmed["build_number"] is None:
            raise RuntimeError("execute_action: a confirmed stop_build requires a build_number")
        job, number = confirmed["job"], confirmed["build_number"]
        state = await ctx.tool("jenkins_build_state")(jenkins, job, number)
        if not state["building"]:
            return {
                "result": {
                    "action": "stop_build",
                    "job": job,
                    "build_number": number,
                    "stopped": False,
                    "outcome": f"Build #{number} was no longer running when the stop was confirmed "
                    f"(result: {state['result']}), so nothing was stopped.",
                }
            }
        await ctx.tool("jenkins_stop_build")(jenkins, job, number)
        return {
            "result": {
                "action": "stop_build",
                "job": job,
                "build_number": number,
                "stopped": True,
                "outcome": f"Stop sent to build #{number}, which was running.",
            }
        }

    if confirmed["action"] == "trigger_build":
        try:
            duplicates = await ctx.tool("jenkins_matching_builds")(jenkins, confirmed["job"], confirmed["parameters"])
        except Exception as exc:
            logger.warning("jenkins_duplicate_check_failed", request_id=ctx.request_id, error=f"{type(exc).__name__}: {exc}")
            duplicates = []
        if duplicates:
            where = ", ".join(
                f"build #{d['number']} (running)" if d["where"] == "running" else f"queue item {d['queue_id']} (queued)"
                for d in duplicates
            )
            return {
                "result": {
                    "action": "trigger_build",
                    "job": confirmed["job"],
                    "parameters": confirmed["parameters"],
                    "triggered": False,
                    "outcome": f"triggerBuild was NOT called, so no build was started: {where} already has exactly "
                    "these parameters. Stop it first or change a parameter to run another one.",
                }
            }
        def result(triggered: bool, outcome: str, **extra) -> dict:
            return {
                "result": {
                    "action": "trigger_build",
                    "job": confirmed["job"],
                    "parameters": confirmed["parameters"],
                    "triggered": triggered,
                    "outcome": outcome,
                    **extra,
                }
            }

        try:
            started = await ctx.tool("jenkins_trigger_build")(jenkins, confirmed["job"], confirmed["parameters"])
        except ValueError as exc:
            return result(False, f"No build was started: {exc}.")
        except Exception as exc:
            landed = await _trigger_landed(ctx, jenkins, confirmed, exc)
            logger.warning("jenkins_trigger_unconfirmed", request_id=ctx.request_id, landed=bool(landed), error=str(exc))
            if landed:
                return result(True, f"The trigger reached Jenkins ({_where(landed)}) although its response was lost.")
            return result(
                False,
                f"No build was started: the trigger failed ({type(exc).__name__}: {exc}) and Jenkins shows no "
                "running or queued build with these parameters.",
            )

        if started["build_number"] is not None:
            outcome = f"Build #{started['build_number']} was started."
        else:
            outcome = (
                f"The build was queued (queue item {started['queue_id']}) and had not started yet when this reply "
                "was written."
            )
        return result(True, outcome, build_number=started["build_number"], queue_id=started["queue_id"])

    raise RuntimeError(f"execute_action: unknown confirmed action {confirmed['action']!r}")


def _where(found: list[dict]) -> str:
    return ", ".join(
        f"build #{d['number']} (running)" if d["where"] == "running" else f"queue item {d['queue_id']} (queued)"
        for d in found
    )


async def _trigger_landed(ctx: StepContext, jenkins: dict, confirmed: dict, cause: Exception) -> list[dict]:
    """After a trigger POST whose response never arrived: did it queue a
    build anyway? The duplicate check before the POST found no build with
    these parameters, so any match now is this request's own. If Jenkins
    cannot be checked either, the outcome is unknown and is raised as such
    rather than risking a second build."""
    await asyncio.sleep(LANDING_WAIT_SECONDS)
    try:
        return await ctx.tool("jenkins_matching_builds")(jenkins, confirmed["job"], confirmed["parameters"])
    except Exception as exc:
        raise RuntimeError(
            f"execute_action: the trigger failed ({type(cause).__name__}: {cause}) and Jenkins could not be checked "
            f"afterwards ({type(exc).__name__}: {exc}); whether a build was started is unknown, check Jenkins "
            "before retrying"
        ) from exc
