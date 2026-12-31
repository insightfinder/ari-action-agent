"""Pushes the fix and opens its pull request, or pauses for approval first when
the request sets `options.require_approval`."""

import re
import uuid
from datetime import datetime, timezone

from ari_oncall_agent.capabilities.propose_pr import key_hunks
from ari_oncall_agent.capabilities.publish_pr import _incident_footer
from ari_oncall_agent.protected_branches import is_protected
from common.capabilities_base import StepContext, StepRefused
from common.redaction import redact_secrets

from ..groups import current_index, of_current_group, per_group
from ..manifests import label_for
from ..request import parse_request
from .triage import Repository, covering_pull

_MAX_IDS_IN_TITLE = 4
_MAX_TITLE = 240
_STATE_TEXT = {"merged": "merged", "open_pr": "open pull request", "not_fixed": "not fixed yet"}


def _upgrades(triage: dict) -> list[str]:
    if triage["kind"] == "dockerfile":
        return ["OS packages"]
    seen: list[str] = []
    for item in triage["packages"]:
        text = f"{label_for(item['package'], triage['kind'])} to {item['target_version']}"
        if text not in seen:
            seen.append(text)
    return seen


def pull_title(triage: dict) -> str:
    upgrades = _upgrades(triage)
    what = ", ".join(upgrades) if len(upgrades) <= 3 else f"{len(upgrades)} dependencies"
    ids = sorted({cve for item in triage["packages"] for cve in item["ids"]})
    shown = ", ".join(ids[:_MAX_IDS_IN_TITLE])
    if len(ids) > _MAX_IDS_IN_TITLE:
        shown += f" and {len(ids) - _MAX_IDS_IN_TITLE} more"
    return f"[{triage['branch']} branch] CVE: Upgrade {what} ({shown})"[:_MAX_TITLE]


def head_branch(triage: dict, request_id: str) -> str:
    slug = re.sub(r"[^a-z0-9.]+", "-", f"{_upgrades(triage)[0]}-{triage['branch']}".lower()).strip("-.")
    # Two groups can carry the same label (a.x:core and b.y:core).
    suffix = f"-{triage['group'] + 1}" if triage.get("group") else ""
    return f"cve/{slug[:80]}-{request_id[:8]}{suffix}"


def _verification(ctx: StepContext) -> str:
    verify = ctx.results.get("verify") or {}
    status, detail = verify.get("status", "skipped"), verify.get("detail", "")
    if status == "passed":
        return f"The project compiles with this change: {detail} No test was run; see this pull request's CI."
    if status == "skipped":
        return "Not built by the agent."
    if status == "already_broken":
        errors = [f"- `{error[:300]}`" for error in verify.get("errors", [])[:5]]
        return "\n".join([f"**This branch did not build before this change either.** {detail}", *errors])
    return f"**The build did not finish, so this change is not verified.** {detail} Check this pull request's CI."


def _approval_verification(ctx: StepContext) -> dict:
    """The approval card knows the on-call kind's statuses only."""
    verify = ctx.results.get("verify") or {}
    status = verify.get("status", "skipped")
    return {"status": status if status in ("passed", "skipped") else "inconclusive", "detail": verify.get("detail", "")}


def pull_body(ctx: StepContext) -> str:
    triage = ctx.results["triage"]
    lines = [f"Fixes known vulnerabilities in `{triage['manifest']}`.", "",
             "| Package | Version | Severity | Fixes | Version taken from |", "|---|---|---|---|---|"]
    for item in triage["packages"]:
        source = f"`{item['version_source']}` branch" if item["version_source"] else "advisory"
        lines.append(f"| `{item['package']}` | {item['target_version']} | {item['severity']} | "
                     f"{', '.join(item['ids'])} | {source} |")
    carried = (ctx.results.get("generate_change") or {}).get("carried") or {}
    resolved = (ctx.results.get("verify") or {}).get("resolved") or {}
    for item in triage["packages"]:
        carriers = carried.get(item["package"], [])
        if carriers:
            text = (f"`{item['package']}` is not declared in this file. It comes with "
                    + ", ".join(f"`{name}`" for name in carriers) + f", which is raised to {item['target_version']}.")
            if resolved.get(item["package"]):
                text += f" Maven now uses {', '.join(resolved[item['package']])} (`mvn dependency:tree`)."
            lines += ["", text]
        others = [name for name in item["family"] if name not in carriers]
        if others:
            lines += ["", f"Moved to {item['target_version']} together with `{item['package']}`, as one release: "
                      + ", ".join(f"`{name}`" for name in others)]
    states = []
    for item in triage["packages"]:
        for state in item["branches"]:
            detail = f" ({state['pr']})" if state["pr"] else ""
            version = f" {state['version']}" if state["version"] else ""
            text = f"- `{state['branch']}`: {label_for(item['package'], triage['kind'])}{version} {_STATE_TEXT[state['state']]}{detail}"
            if text not in states:
                states.append(text)
    if states:
        lines += ["", "**Other branches**", *states]
    lines += ["", f"**Build:** {_verification(ctx)}"]
    if triage["incomplete_prs"]:
        lines += ["", "**Open pull requests this one replaces** (they leave part of the fix out): "
                  + ", ".join(triage["incomplete_prs"])]
    if triage["closed_prs"]:
        lines += ["", "Earlier closed attempts: " + ", ".join(triage["closed_prs"])]
    footer = _incident_footer(ctx.config)
    if footer:
        lines += ["", footer]
    return "\n".join(lines)


async def _covered_meanwhile(ctx: StepContext) -> str | None:
    """Another run may have opened the same fix while this one was building."""
    request = parse_request(ctx.config)
    repository = Repository(ctx, request)
    planned = {item["package"]: item for item in ctx.results["triage"]["packages"]}
    url = None
    for fix in request.fixes:
        item = planned.get(fix.package)
        if not item:
            continue
        pull, _ = await covering_pull(
            repository, request, fix, item["target_version"], must_match=item["version_source"] is not None
        )
        if not pull or pull["head_ref"] == head_branch(ctx.results["triage"], ctx.request_id):
            return None
        url = pull["url"]
    return url


async def _publish(ctx: StepContext) -> dict:
    change = ctx.results["generate_change"]
    if change["status"] != "changed" or (ctx.results.get("verify") or {}).get("status") == "rejected":
        return {"status": "skipped"}
    if (ctx.config.get("options") or {}).get("skip_pr"):
        return {"status": "skipped"}
    duplicate = await _covered_meanwhile(ctx)
    if duplicate:
        return {"status": "duplicate", "covered_by": duplicate}

    repo_dir = ctx.require_cloned_repo()
    triage, repo = ctx.results["triage"], ctx.config["repo"]
    title, body = pull_title(triage), pull_body(ctx)
    branch = head_branch(triage, ctx.request_id)
    if is_protected(repo["url"], branch):
        raise StepRefused(f"refusing to push protected branch {branch!r}")

    if await ctx.tool("git_changed_files")(repo_dir):
        await ctx.tool("git_add")(repo_dir, change["changed_files"])
        await ctx.tool("git_commit")(repo_dir, title)
    elif await ctx.tool("git_head_subject")(repo_dir) != title:
        # A retry finds its own commit here. Anything else is a fresh checkout
        # made after the worker was replaced, without the change in it.
        raise StepRefused("the edited checkout was lost before it could be pushed; send the request again")
    await ctx.tool("git_push")(repo_dir, repo, branch)

    slug = triage["report"]["repo"]
    if not (ctx.config.get("options") or {}).get("require_approval"):
        pr = await ctx.tool("github_create_pr")(repo, slug, title, body, branch, triage["branch"])
        return {"status": "opened", "pr": pr}

    return {
        "status": "awaiting_approval",
        "requires_approval": True,
        # Field names are what ari_oncall_agent's publish_pr and mcp-service read.
        "pending_action": {
            "id": str(uuid.uuid4()),
            "action": "open_pull_request",
            "action_name": "Open pull request",
            "repo": slug,
            "repo_url": repo["url"],
            "branch": branch,
            "base_ref": triage["branch"],
            "title": title,
            "body": body,
            "changed_files": change["changed_files"],
            "key_hunks": redact_secrets(key_hunks(change["diff"])),
            "verification": _approval_verification(ctx),
            "branch_pushed": True,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
    }


def group_outcome(results: dict, publish: dict) -> dict | None:
    """What became of the current group, or None when it was never edited."""
    triage, change = of_current_group(results, "triage"), of_current_group(results, "generate_change")
    if not triage.get("packages") or change.get("status") in (None, "skipped"):
        return None
    verify = of_current_group(results, "verify")
    outcome = {
        "packages": [item["package"] for item in triage["packages"]],
        "cves": sorted({cve for item in triage["packages"] for cve in item["ids"]}),
    }
    if change["status"] == "changed":
        outcome["build"] = verify.get("build") or {"status": verify.get("status", "skipped"), "detail": "", "errors": []}
    if publish.get("status") == "opened":
        return {**outcome, "status": "opened", "pr": publish["pr"]["url"]}
    if publish.get("status") == "duplicate":
        return {**outcome, "status": "duplicate", "pr": publish["covered_by"]}
    if change["status"] == "refused":
        return {**outcome, "status": "failed", "reason": change["failure"]}
    if verify.get("status") in ("rejected", "failed"):
        return {**outcome, "status": "failed", "reason": verify.get("detail", "")}
    return {**outcome, "status": {"changed": "prepared"}.get(change["status"], change["status"])}


@per_group
async def run(ctx: StepContext) -> dict:
    result = await _publish(ctx)
    earlier = (ctx.results.get("publish_pr") or {}) if current_index(ctx.results) else {}
    outcome = group_outcome(ctx.results, result)
    groups = earlier.get("groups", []) + ([outcome] if outcome else [])
    if groups:
        result.update(groups=groups, fixes={"groups": groups})
    if earlier.get("pr"):
        # Callers that know one pull request per run get the first.
        result["pr"] = earlier["pr"]
    return result
