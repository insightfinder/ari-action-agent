"""Builds the change and decides, by exit code, whether it still compiles.

A build that fails is run once more on the branch as it was before the edit:
a branch that never compiled must neither block its security fix nor be
reported as compiling. The test suite is left to the pull request's own CI; on
a large repository it outlasts this step."""

import re
import time

from common.capabilities_base import StepContext

from ..groups import per_group, several_groups
from ..manifests import UNPINNED_KINDS
from ..versions import compare

# Left for removing the second checkout and reporting before Temporal cuts the step off.
_MARGIN_SECONDS = 45
_MIN_BUILD_SECONDS = 60
_DEFAULT_SECONDS = 1200
_MAX_ERRORS = 20
_MAX_EDITS = 2
_SOURCE = r"\S+?\.(?:java|kts?|groovy|scala|go|tsx?|jsx?|vue|svelte|py|proto)"
_LOCATED = re.compile(rf"^(?:\[ERROR\]\s+|vet:\s+)?({_SOURCE})(?::\[|:|\()(\d+)(?:[,:]\d+)?[\])]?[:\s-]*(.+)$")
_UNRESOLVED = re.compile(r"(?:Could not find artifact|Failure to find)\s+([\w.-]+(?::[\w.-]+){2,4})")
_TEST_COMPILE = re.compile(r"Failed to execute goal \S*maven-compiler-plugin:\S*:testCompile")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def build_errors(output: str, root: str) -> list[str]:
    """The errors that name a source line or an unresolved artifact, with
    paths relative to `root` so that two checkouts can be compared."""
    prefix = root.replace("\\", "/").rstrip("/") + "/"
    found: dict[str, None] = {}
    for raw in _ANSI.sub("", output).splitlines():
        line = raw.strip()
        match = _LOCATED.match(line)
        if match:
            path = match.group(1).replace("\\", "/").removeprefix(prefix).removeprefix("./")
            found[f"{path}:{match.group(2)} {match.group(3).strip()}"] = None
        for artifact in _UNRESOLVED.findall(line):
            found[f"cannot resolve {artifact}"] = None
    return list(found)


def _tail(output: str) -> str:
    return "\n".join(_ANSI.sub("", output).splitlines()[-40:])[-4000:]


def _result(status: str, detail: str, errors: list[str] = (), **extra) -> dict:
    errors = list(errors)[:_MAX_ERRORS]
    return {"status": status, "detail": detail, "errors": errors,
            "build": {"status": status, "detail": detail, "errors": errors[:5]}, **extra}


def _failed(ctx: StepContext, detail: str, errors: list[str], **extra) -> dict:
    result = _result("failed", detail, errors, **extra)
    if ctx.results["generate_change"].get("round", 1) >= _MAX_EDITS and several_groups(ctx):
        # "failed" would end the run; the other groups still have their turn.
        result["status"] = "rejected"
    return result


async def _not_carried(ctx: StepContext, timeout: float) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """(what Maven uses of the packages that were not declared, the ones among
    them that raising their carrier did not move)."""
    triage, carried = ctx.results["triage"], ctx.results["generate_change"].get("carried") or {}
    if not carried:
        return {}, {}
    resolved = await ctx.tool("resolved_versions")(
        ctx.config["repo"]["url"], ctx.require_cloned_repo(), triage["manifest"], list(carried), timeout) or {}
    targets = {item["package"]: item["target_version"] for item in triage["packages"]}
    return resolved, {name: versions for name, versions in resolved.items()
                      if any(compare(version, targets[name]) != 0 for version in versions)}


@per_group
async def run(ctx: StepContext) -> dict:
    if ctx.results["generate_change"]["status"] != "changed":
        return {"status": "skipped"}
    triage = ctx.results["triage"]
    kind, manifest = triage["kind"], triage["manifest"]
    if kind in UNPINNED_KINDS:
        return {"status": "skipped", "build": {"status": "skipped"}}

    repo_dir, repo_url = ctx.require_cloned_repo(), ctx.config["repo"]["url"]
    deadline = time.monotonic() + (ctx.step_deadline_seconds or _DEFAULT_SECONDS) - _MARGIN_SECONDS
    build = ctx.tool("build_project")
    changed = await build(repo_url, repo_dir, manifest, kind, deadline - time.monotonic())
    command = changed["command"]
    resolved = {}
    if changed["status"] in ("ok", "error"):
        resolved, wrong = await _not_carried(ctx, deadline - time.monotonic())
        if wrong:
            lines = [f"Maven still uses {name} {', '.join(versions)}. Raising the package that brings it along is not "
                     "enough: pin it as the rules say." for name, versions in wrong.items()]
            return _failed(ctx, " ".join(lines), lines, failure="\n".join(lines), not_carried=list(wrong))
    if changed["status"] == "ok":
        return _result("passed", f"`{command}` succeeded.", resolved=resolved)
    if changed["status"] != "error":
        reason = "ran out of time" if changed["status"] == "timeout" else "was killed, most likely for lack of memory"
        return _result("unfinished", f"`{command}` {reason}.", log=_tail(changed["output"]))

    errors = build_errors(changed["output"], repo_dir)
    if deadline - time.monotonic() < _MIN_BUILD_SECONDS:
        return _result("unfinished", f"`{command}` failed, and no time was left to build the branch without the change "
                       "for comparison.", errors, log=_tail(changed["output"]))
    try:
        baseline_dir = await ctx.tool("add_baseline")(repo_dir)
        before = await build(repo_url, baseline_dir, manifest, kind, deadline - time.monotonic())
    finally:
        await ctx.tool("remove_baseline")(repo_dir)
    if before["status"] in ("timeout", "killed"):
        return _result("unfinished", f"`{command}` failed, and the build of the branch without the change did not "
                       "finish, so the two could not be compared.", errors, log=_tail(changed["output"]))

    known = set(build_errors(before["output"], baseline_dir)) if before["status"] == "error" else set()
    new = [error for error in errors if error not in known]
    # Known errors that are gone while the build still fails: it now stops
    # earlier, for a reason that names no source line.
    if before["status"] == "ok" or new or (known and not errors):
        failure = "\n".join([*new[:_MAX_ERRORS], "", _tail(changed["output"])]).strip()
        return _failed(ctx, f"`{command}` fails with this change for a reason the branch does not have without it.", new,
                       failure=failure)
    detail = f"`{command}` fails on this branch with and without this change"
    detail += ", with the same errors." if errors else "; its output names no source line to compare."
    if kind == "maven" and _TEST_COMPILE.search(changed["output"]):
        detail += " The main sources compile; the test sources do not."
    return _result("already_broken", detail, errors, log=_tail(changed["output"]), resolved=resolved)
