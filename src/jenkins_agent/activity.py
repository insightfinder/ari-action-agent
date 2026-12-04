"""What Jenkins is running and queueing right now, read over REST before the
model starts and handed to it as facts.

On 2026-12-04 two answers a few minutes apart disagreed about the same
state: one listed two NBC builds as running, the next said every executor
was idle. Both builds were running on flyweight (one-off) executors, which
the plugin's getStatus executor count does not include, so whether the
model noticed them depended on which tools it happened to call."""

from datetime import datetime, timezone

import structlog

from common.capabilities_base import StepContext

logger = structlog.get_logger()

_MAX_LISTED = 30


def _when(millis) -> str:
    if not millis:
        return "unknown time"
    return datetime.fromtimestamp(millis / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


async def activity_facts(ctx: StepContext) -> str:
    try:
        activity = await ctx.tool("jenkins_current_activity")(ctx.config["jenkins"])
    except Exception as exc:
        logger.warning(
            "jenkins_activity_failed",
            request_id=ctx.request_id,
            capability=ctx.capability,
            error=f"{type(exc).__name__}: {exc}",
        )
        return ""

    running, queue = activity["running"], activity["queue"]
    logger.info(
        "jenkins_activity",
        request_id=ctx.request_id,
        capability=ctx.capability,
        running=len(running),
        queued=len(queue),
    )
    lines = [
        "\n\nLive Jenkins activity, read from the REST API just now (authoritative: when asked what is "
        "running or queued, report exactly this, including builds on one-off/flyweight executors, "
        "and do not contradict it):",
        f"Running builds: {len(running)}",
    ]
    lines += [
        f"- {b['job']} #{b['number']} on {b['node']}, started {_when(b['started'])}" for b in running[:_MAX_LISTED]
    ]
    lines.append(f"Queue items: {len(queue)}")
    lines += [
        f"- {q['job']}: {'blocked' if q['blocked'] else 'buildable' if q['buildable'] else 'waiting'}"
        f"{', stuck' if q['stuck'] else ''}, queued since {_when(q['since'])}; reason: {q['why'] or 'none given'}"
        for q in queue[:_MAX_LISTED]
    ]
    return "\n".join(lines)
