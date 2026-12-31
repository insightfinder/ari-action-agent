"""Edits the manifest with opencode, then checks the result against the plan.

The model decides how the change is written; whether it is right is read back
from the files. A failed check goes back to the same session as a correction,
and a change that never passes is not published."""

import os
import posixpath
import re
import time
from dataclasses import replace

from common.capabilities_base import StepContext, StepRefused
from common.capabilities_registry import get_capability
from common.opencode_runtime import merge_traces
from common.redaction import redact_secrets

from ..conventions import CONVENTIONS
from ..groups import of_current_group, per_group, several_groups
from ..manifests import (
    UNPINNED_KINDS, allowed_files, changed_elsewhere, excluded_from, family_stragglers, files_to_read, pinned_versions,
)
from ..versions import compare
from .triage import UNPARSEABLE, nothing_to_fix

_MAX_ROUNDS = 3
# Less than this left in the step is not enough for another edit and its checks.
_MIN_ROUND_SECONDS = 240
_ID = re.compile(r"CVE-\d{4}-\d{4,}|GHSA(?:-[a-z0-9]{4}){3}", re.IGNORECASE)


def _instruction(triage: dict, failure: str | None) -> str:
    lines = [
        f"Fix the dependency vulnerabilities below in {triage['manifest']}. This checkout is branch "
        f"{triage['branch']}.",
        "",
    ]
    for item in triage["packages"]:
        lines.append(f"- {item['package']}: move to exactly {item['target_version']} (fixes {', '.join(item['ids'])})")
        carried_by = item.get("carried_by") or []
        others = [name for name in item["family"] if name not in carried_by]
        if carried_by:
            lines.append(f"  This file does not declare it. {', '.join(carried_by)} brings it along, so change that "
                         f"version to {item['target_version']} in place, with one short comment above it, and nothing "
                         f"else: no entry and no <exclusion> for {item['package']}.")
        if others:
            lines.append(f"  Released together with it, so move to {item['target_version']} as well: {', '.join(others)}")
    lines += ["", "Rules:", CONVENTIONS[triage["kind"]], "",
              f"Edit only these files: {', '.join(sorted(allowed_files(triage['manifest'], triage['kind'])))}. "
              "Do not use any other version, change any other dependency, or touch source code."]
    shown = set()
    for item in triage["packages"]:
        if item["example"] and item["example"] not in shown:
            shown.add(item["example"])
            lines += ["", f"Branch {item['version_source']} already has the fix for {item['package']}. Write it the "
                      "same way here: same entries, operator, position and comment wording. Take over nothing "
                      "about other packages. Its lines, for reference only:", "<<<", item["example"], ">>>"]
    if failure:
        lines += ["", "The build failed after the previous edit. Correct the manifest if the versions are the "
                  f"cause:\n{failure[-6000:]}"]
    return "\n".join(lines)


def _read(repo_dir: str, paths: list[str]) -> dict[str, str]:
    texts = {}
    for path in paths:
        full = os.path.join(repo_dir, path)
        if os.path.isfile(full) and not os.path.islink(full):
            with open(full, encoding="utf-8", errors="replace") as handle:
                texts[path] = handle.read()
    return texts


def check_change(triage: dict, before: dict, after: dict, changed: list[str], diff: str) -> list[str]:
    """What is wrong with the edit, as instructions to correct it."""
    kind = triage["kind"]
    if not changed:
        return ["No file was changed."]
    problems = []
    outside = sorted(set(changed) - allowed_files(triage["manifest"], kind))
    if outside:
        problems.append(f"Files outside the allowed list were changed; restore them: {', '.join(outside)}")

    for item in triage["packages"]:
        package, target = item["package"], item["target_version"]
        if kind not in UNPINNED_KINDS:
            try:
                versions = pinned_versions(after, kind, package)
                left = family_stragglers(
                    before, after, kind, package, target, item["current_version"], item["family"])
            except UNPARSEABLE as exc:
                return [f"{triage['manifest']} can no longer be parsed: {exc}"]
            carried_by = item.get("carried_by") or []
            if carried_by:
                if versions:
                    problems.append(f"Remove the entry for {package}: {', '.join(carried_by)} at {target} brings it along.")
                excluding = sorted(set(excluded_from(after, package)) - set(excluded_from(before, package)))
                if excluding:
                    problems.append(f"Remove the <exclusion> of {package} from {', '.join(excluding)}.")
                for name in carried_by:
                    if any(compare(version, target) != 0 for version in pinned_versions(after, kind, name) or ["0"]):
                        problems.append(f"{name} must be exactly {target}.")
            elif not versions:
                problems.append(f"{package} is not pinned; pin it at {target}.")
            elif any(compare(version, target) != 0 for version in versions):
                problems.append(f"{package} is at {', '.join(versions)}; it must be exactly {target}.")
            if left:
                problems.append(f"Move the rest of the family to the same release: {', '.join(left)}")
        elif kind == "imagejar" and target not in after.get(triage["manifest"], ""):
            problems.append(f"{target} does not appear in {triage['manifest']}.")

    elsewhere = changed_elsewhere(before, after, kind, triage["packages"])
    if elsewhere:
        problems.append("Only the packages listed may change. Restore these exactly as they were, or remove them if "
                        f"you added them: {', '.join(elsewhere)}")

    added = "\n".join(line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++"))
    expected = {cve.upper() for item in triage["packages"] for cve in item["ids"]}
    known = expected | {cve.upper() for text in before.values() for cve in _ID.findall(text)}
    known |= {cve.upper() for item in triage["packages"] for cve in _ID.findall(item["example"])}
    invented = sorted({cve.upper() for cve in _ID.findall(added)} - known)
    if invented:
        problems.append(f"The comment names ids that are not part of this request; remove them: {', '.join(invented)}")
    if kind != "npm" and not any(cve in "\n".join(after.values()).upper() for cve in expected):
        problems.append(f"Add the comment naming the ids fixed: {', '.join(sorted(expected))}")
    return list(dict.fromkeys(problems))


def reindented(diff: str) -> list[str]:
    """Lines the edit changed in nothing but their indentation."""
    lines = diff.splitlines()
    removed = [line[1:] for line in lines if line.startswith("-") and not line.startswith("---")]
    added = [line[1:] for line in lines if line.startswith("+") and not line.startswith("+++")]
    exact, stripped = set(added), {line.strip() for line in added}
    return [line for line in removed if line.strip() and line not in exact and line.strip() in stripped]


async def _edit(ctx: StepContext) -> dict:
    if nothing_to_fix(ctx):
        return {"status": "skipped"}
    repo_dir = ctx.require_cloned_repo()
    triage = ctx.results["triage"]
    kind, manifest = triage["kind"], triage["manifest"]
    paths = files_to_read(manifest, kind)
    opencode = ctx.tool("opencode")

    before = {}
    for path in paths:
        text = await ctx.tool("git_file_at_head")(repo_dir, path)
        if text is not None:
            before[path] = text

    previous = of_current_group(ctx.results, "generate_change")
    verified = of_current_group(ctx.results, "verify") if previous else {}
    failure = verified.get("failure")
    # The build showed that raising the carrier does not reach these.
    triage = {**triage, "packages": [
        {**item, "carried_by": []} if item["package"] in verified.get("not_carried", []) else item
        for item in triage["packages"]]}
    carried = {item["package"]: item["carried_by"] for item in triage["packages"] if item.get("carried_by")}
    instruction = _instruction(triage, failure)
    trace, problems = None, []
    started = time.monotonic()
    for attempt in range(_MAX_ROUNDS):
        # The rounds share one step deadline. Given the whole of it each, a
        # later one would be killed from outside with nothing reported.
        left = ctx.step_deadline_seconds and ctx.step_deadline_seconds - (time.monotonic() - started)
        if attempt and left and left < _MIN_ROUND_SECONDS:
            problems.append("no time was left for another correction")
            break
        if attempt:
            instruction = "Checking your edit found these problems. Fix them:\n- " + "\n- ".join(problems)
        # Continued when this step runs again after a failed build. Another
        # group starts its own session: it must not see the previous edit.
        round_ctx = replace(ctx, step_deadline_seconds=left)
        result = await opencode(round_ctx, instruction, continue_session=bool(attempt or previous))
        trace = merge_traces(trace, result["trace"]) if trace else result["trace"]

        allowed = allowed_files(manifest, kind)
        lock_error = await ctx.tool("refresh_lock")(repo_dir, posixpath.dirname(manifest), kind)
        created = [path for path in await ctx.tool("git_untracked_files")(repo_dir) if path in allowed]
        await ctx.tool("git_intent_to_add")(repo_dir, created)
        changed = await ctx.tool("git_changed_files")(repo_dir)
        diff = await ctx.tool("git_diff")(repo_dir)
        problems = check_change(triage, before, _read(repo_dir, paths), changed, diff)
        if lock_error:
            problems.append(lock_error)
        shifted = reindented(diff)
        enough = not left or left - (time.monotonic() - started) > 2 * _MIN_ROUND_SECONDS
        if not problems and shifted and attempt == 0 and enough:
            # Worth one correction, never worth refusing the fix.
            problems = [f"{len(shifted)} lines only changed their indentation, for example `{shifted[0].strip()}`. "
                        "Restore the original indentation of every line whose content did not change, and give new "
                        "lines the same indentation as their neighbours."]
        if not problems:
            return {"status": "changed", "changed_files": changed, "diff": diff, "trace": trace, "carried": carried,
                    "round": previous.get("round", 0) + 1}
        if not changed and kind in UNPINNED_KINDS:
            return {"status": "rebuild_only", "changed_files": [], "trace": trace}

    raise StepRefused("the edit still fails its checks, so nothing was published: " + "; ".join(problems))


@per_group
async def run(ctx: StepContext) -> dict:
    try:
        return await _edit(ctx)
    except Exception as exc:
        # Raising ends the run, and with it the groups that still wait.
        retry = not isinstance(exc, StepRefused) and (ctx.attempt or 1) < get_capability(ctx.capability).retry.max_attempts
        if retry or not several_groups(ctx):
            raise
        return {"status": "refused", "changed_files": [], "failure": redact_secrets(str(exc))[:2000]}
