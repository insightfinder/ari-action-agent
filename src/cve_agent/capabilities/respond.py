"""The reply, written from the step results without a model: every fact in it
is already structured, and a paraphrase could only get one wrong."""

from common.capabilities_base import StepContext
from common.redaction import redact_secrets

from ..groups import current_index, related_groups
from ..request import parse_request
from .publish_pr import group_outcome


def _finding(entry: dict) -> str:
    cves = ", ".join(entry["cves"])
    if entry["status"] == "no_fix_released":
        return f"- {cves}: no fixed version has been released yet."
    head = f"- {entry['package']} ({cves}): "
    if entry["status"] == "already_fixed":
        return head + f"already fixed at {entry['target_version']} on this branch; the image only needs a rebuild."
    if entry["status"] == "open_pr":
        return head + f"already covered by an open pull request, {entry['pr']}"
    text = f"{entry['current_version'] or 'unpinned'} -> {entry['target_version']}"
    if entry.get("moved_together"):
        text += f", together with {', '.join(entry['moved_together'])}"
    return head + text


def _outcome(ctx: StepContext) -> str:
    status = ctx.params.get("pipeline_status")
    change = ctx.results.get("generate_change") or {}
    publish = ctx.results.get("publish_pr") or {}
    approved = ctx.results.get("open_approved_pr") or {}
    pr = publish.get("pr") or approved.get("pr")
    if pr:
        return f"Opened pull request {pr['url']}"
    if status == "failed":
        return f"No pull request was opened. {redact_secrets(str(ctx.params.get('failure_reason') or 'The run failed.'))}"
    if status == "needs_approval":
        return f"Waiting for approval to open: {publish['pending_action']['title']}"
    if publish.get("status") == "duplicate":
        return f"No pull request was opened: {publish['covered_by']} appeared meanwhile and already has this fix."
    if change.get("status") == "rebuild_only":
        return "No pull request was needed: the image already picks up the fix when it is rebuilt."
    if change.get("status") == "changed":
        return "The fix was prepared, but no pull request was requested."
    return "No pull request was needed."


def _build(ctx: StepContext) -> str | None:
    """What the build said about the edit, or None when nothing was edited."""
    if (ctx.results.get("generate_change") or {}).get("status") != "changed":
        return None
    verify = ctx.results.get("verify") or {}
    status, detail = verify.get("status", "skipped"), verify.get("detail", "")
    errors = [f"  - {error[:300]}" for error in verify.get("errors", [])[:5]]
    if status == "passed":
        return "Build: passed with this change. No test was run."
    if status == "failed":
        return "\n".join([f"Build: failed with this change. {detail}".strip(), *errors])
    if status == "already_broken":
        return "\n".join([f"Build: this branch did not build before the change either. {detail}", *errors])
    if status == "skipped":
        return "Build: not run."
    opened = (ctx.results.get("publish_pr") or {}).get("pr")
    return (f"Build: did not finish, so the change is not verified. {detail}".strip()
            + (" Check the pull request's CI." if opened else ""))


def _groups(ctx: StepContext) -> list[list[str]]:
    try:
        groups = related_groups(parse_request(ctx.config))
    except ValueError:
        return []
    return [[fix.package for fix in group] for group in groups]


def _group_line(outcome: dict) -> str:
    head = f"- {', '.join(outcome['packages'])}: "
    build = (outcome.get("build") or {}).get("status")
    built = {
        "passed": " The build passed; no test was run.",
        "already_broken": " This branch did not build before the change either.",
        "skipped": " Not built.",
    }.get(build, " The build did not finish, so the change is not verified." if build else "")
    if outcome["status"] == "opened":
        return f"{head}opened {outcome['pr']}.{built}"
    if outcome["status"] == "duplicate":
        return f"{head}not opened, {outcome['pr']} appeared meanwhile and already has this fix."
    if outcome["status"] == "rebuild_only":
        return f"{head}no pull request needed, the image picks up the fix when it is rebuilt."
    if outcome["status"] == "failed":
        errors = "".join(f"\n  - {error[:300]}" for error in (outcome.get("build") or {}).get("errors", [])[:5])
        return f"{head}not fixed. {redact_secrets(outcome['reason'])[:600]}{errors}"
    return f"{head}the fix was prepared, but no pull request was requested.{built}"


def _several(ctx: StepContext, groups: list[list[str]]) -> dict:
    """The reply of a run over several groups, each with a pull request of its own."""
    status = ctx.params.get("pipeline_status")
    publish = ctx.results.get("publish_pr") or {}
    done = publish.get("groups", [])
    index = current_index(ctx.results)
    # A run that stopped inside a group left that one out of the list.
    if publish.get("group") != index:
        stopped = group_outcome(ctx.results, {})
        if stopped and status == "failed":
            done = [*done, {**stopped, "status": "failed", "reason": str(ctx.params.get("failure_reason") or "")}]
    opened = sum(outcome["status"] == "opened" for outcome in done)
    failed = sum(outcome["status"] == "failed" for outcome in done)
    head = f"Opened {opened} pull request{'' if opened == 1 else 's'}, one for each group of related packages."
    if not opened:
        head = "No pull request was opened."
    if failed:
        head += f" {failed} of the {len(groups)} groups could not be fixed."
    if status == "needs_approval":
        head = f"Waiting for approval to open: {publish['pending_action']['title']}"
    elif status == "failed" and not failed:
        head += f" {redact_secrets(str(ctx.params.get('failure_reason') or 'The run failed.'))}"
    lines = [head]
    report = (ctx.results.get("triage") or {}).get("report")
    if report:
        lines += ["", f"{report['repo']}, branch {report['branch']}, {report['manifest']}:"]
        lines += [_finding(entry) for entry in report["findings"]]
    if done:
        lines += ["", "Result of each group:", *[_group_line(outcome) for outcome in done]]
    reached = publish.get("group") == index or len(done) > len(publish.get("groups", []))
    waiting = groups[index + reached:]
    if waiting:
        lines += ["", "Not reached in this run; send the same request again to fix them:",
                  *[f"- {', '.join(names)}" for names in waiting]]
    return {"message": "\n".join(lines)}


async def run(ctx: StepContext) -> dict:
    groups = _groups(ctx)
    if len(groups) > 1:
        return _several(ctx, groups)
    lines = [_outcome(ctx)]
    report = (ctx.results.get("triage") or {}).get("report")
    if report:
        lines += ["", f"{report['repo']}, branch {report['branch']}, {report['manifest']}:"]
        lines += [_finding(entry) for entry in report["findings"]]
    build = _build(ctx)
    if build:
        lines += ["", build]
    return {"message": "\n".join(lines)}
