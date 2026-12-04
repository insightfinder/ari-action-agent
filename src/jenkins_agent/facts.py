"""Facts read over REST, written out as plain text for the one model call each
read step makes.

On 2026-12-04 the read steps still ran opencode with the Jenkins MCP plugin,
and opencode started stalling for 90-285 s at full CPU between steps, inside
the worker only and with nothing in its own log; by mid-morning most calls
stalled and requests failed. The read steps now fetch what they need over
REST in code and ask the model once, with no tools: the model interprets the
request and the facts, and every fact it can state was read by this code."""

import json
import re

from common.capabilities_base import StepContext
from jenkins_agent.timefmt import format_duration, format_time


def when(millis) -> str:
    return format_time(millis) if millis else "unknown time"


def took(millis) -> str:
    return format_duration(millis) if millis else "unknown"


def build_line(build: dict) -> str:
    state = "RUNNING" if build.get("building") else (build.get("result") or "UNKNOWN")
    params = ", ".join(f"{k}={v}" for k, v in (build.get("parameters") or {}).items())
    line = f"#{build.get('number')} {state}, started {when(build.get('timestamp'))}"
    if not build.get("building"):
        line += f", took {took(build.get('duration'))}"
    return line + (f", parameters: {params}" if params else "")


def job_text(detail: dict) -> str:
    lines = [f"Job: {detail['job']}"]
    if detail.get("description"):
        lines.append(f"Description: {detail['description']}")
    lines.append(f"Buildable: {detail.get('buildable')}; waiting in the queue now: {detail.get('in_queue')}")
    if detail.get("health"):
        lines.append("Jenkins health report: " + "; ".join(h for h in detail["health"] if h))
    if detail.get("parameters"):
        lines.append("Parameters it defines:")
        for p in detail["parameters"]:
            extra = []
            if p.get("type"):
                extra.append(p["type"])
            if p.get("choices"):
                extra.append("choices: " + ", ".join(map(str, p["choices"])))
            extra.append(f"default: {json.dumps(p.get('default'))}")
            if p.get("description"):
                extra.append(p["description"])
            lines.append(f"- {p['name']} ({'; '.join(extra)})")
    else:
        lines.append("Parameters it defines: none")
    builds = detail.get("builds") or []
    counts: dict[str, int] = {}
    for b in builds:
        key = "RUNNING" if b.get("building") else (b.get("result") or "UNKNOWN")
        counts[key] = counts.get(key, 0) + 1
    lines.append(
        f"Its {len(builds)} most recent builds ("
        + ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
        + "), newest first:"
        if builds
        else "It has no builds."
    )
    lines += [f"- {build_line(b)}" for b in builds]
    return "\n".join(lines)


def build_text(job: str, detail: dict) -> str:
    lines = [f"Build {job} {build_line(detail)}"]
    if detail.get("causes"):
        lines.append("Started because: " + "; ".join(detail["causes"]))
    tests = detail.get("tests")
    if tests:
        lines.append(f"Test report: {tests.get('fail')} failed, {tests.get('pass')} passed, {tests.get('skip')} skipped")
        lines += [f"- FAILED {c['case']}: {c['error']}" for c in tests.get("failed_cases") or []]
    else:
        lines.append("Test report: none")
    size = detail.get("log_size") or 0
    tail = detail.get("log_tail") or ""
    if tail:
        shown = "the whole log" if len(tail.encode()) >= size else f"the last {len(tail.encode())} of {size} bytes"
        lines.append(f"Console log ({shown}):\n{tail}")
    else:
        lines.append("Console log: empty or unavailable")
    return "\n".join(lines)


def build_number_in(text: str) -> int | None:
    match = re.search(r"(?:#|\bbuild\s+(?:number\s+)?#?)(\d+)\b", text, re.IGNORECASE)
    return int(match.group(1)) if match else None


async def ask(ctx: StepContext, system: str, user: str) -> str:
    return await ctx.tool("llm_complete")(ctx.config["llm"], system, user)
