"""The reply, written from the step results without a model: every fact in it
is already structured, and a paraphrase could only get one wrong."""

from common.capabilities_base import StepContext
from common.redaction import redact_secrets


def _finding(entry: dict) -> str:
    cves = ", ".join(entry["cves"])
    if entry["status"] == "no_fix_released":
        return f"- {cves}: no fixed version has been released yet."
    head = f"- {entry['package']} ({cves}): "
    if entry["status"] == "already_fixed":
        return head + f"already fixed at {entry['target_version']} on this branch; the image only needs a rebuild."
    if entry["status"] == "open_pr":
        return head + f"already covered by an open pull request, {entry['pr']}"
    return head + f"{entry['current_version'] or 'unpinned'} -> {entry['target_version']}"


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


async def run(ctx: StepContext) -> dict:
    lines = [_outcome(ctx)]
    report = (ctx.results.get("triage") or {}).get("report")
    if report:
        lines += ["", f"{report['repo']}, branch {report['branch']}, {report['manifest']}:"]
        lines += [_finding(entry) for entry in report["findings"]]
    if (ctx.results.get("verify") or {}).get("status") == "inconclusive":
        lines += ["", "The build did not finish, so the change is not verified. Check the pull request's CI."]
    return {"message": "\n".join(lines)}
