"""Decides, from GitHub alone and without a model, what still needs fixing on
the branch and at which version."""

import json
import xml.etree.ElementTree as ET

import yaml

from common.capabilities_base import StepContext

from ..groups import current_index, per_group, related_groups
from ..manifests import (
    UNPINNED_KINDS, carriers, excerpt, family_candidates, family_stragglers, files_to_read, maven_parent, pinned_versions,
)
from ..request import CveRequest, PackageFix, parse_request, reference_order

_OPEN_PAGES = 5
# One release publishes all its artifacts within minutes. Unrelated projects of a
# group that reach the same version number do so months apart.
_SAME_RELEASE_SECONDS = 86400
UNPARSEABLE = (ET.ParseError, json.JSONDecodeError, yaml.YAMLError)


class Repository:
    """The reads one triage makes, each fetched once."""

    def __init__(self, ctx: StepContext, request: CveRequest):
        self._ctx = ctx
        self._request = request
        self._files: dict = {}
        self._pulls: dict = {}
        self._released: dict = {}
        self._central: dict = {}

    async def manifest(self, ref: str, slug: str | None = None) -> dict[str, str] | None:
        key = (slug or self._request.slug, ref)
        if key not in self._files:
            texts = {}
            for path in files_to_read(self._request.manifest, self._request.kind):
                text = await self._ctx.tool("github_get_file")(self._ctx.config["repo"], key[0], path, ref)
                if text is not None:
                    texts[path] = text
            self._files[key] = texts if self._request.manifest in texts else None
        return self._files[key]

    async def pulls(self, base: str, state: str) -> list[dict]:
        key = (base, state)
        if key not in self._pulls:
            self._pulls[key] = await self._ctx.tool("github_list_pulls")(
                self._ctx.config["repo"], self._request.slug, base, state, _OPEN_PAGES if state == "open" else 1
            )
        return self._pulls[key]

    async def _release_time(self, package: str, version: str) -> float | None:
        key = (package, version)
        if key not in self._released:
            self._released[key] = await self._ctx.tool("maven_release_time")(package, version)
        return self._released[key]

    async def family_members(self, base: dict[str, str], fix: PackageFix, version: str) -> list[str]:
        """Packages the branch still has on the old release and that were
        published together with `version` of this one."""
        names = family_candidates(base, self._request.kind, fix.package, fix.current_version, version)
        published = await self._release_time(fix.package, version) if names else None
        if published is None:
            return []
        members = []
        for name in names:
            other = await self._release_time(name, version)
            if other is not None and abs(other - published) <= _SAME_RELEASE_SECONDS:
                members.append(name)
        return members

    async def _ask(self, tool: str, *question: str):
        key = (tool, *question)
        if key not in self._central:
            self._central[key] = await self._ctx.tool(tool)(*question)
        return self._central[key]

    async def _brought(self, texts: dict[str, str], package: str, version: str | None = None) -> dict[str, str]:
        """Declared packages that bring `package` along, with the version each
        one brings; `version` asks as if they were at that release."""
        found = {}
        for name, declared in carriers(texts, package).items():
            brought = await self._ask("maven_brought_version", name, version or declared, package)
            if brought:
                found[name] = brought
        parent = maven_parent(texts) if found else None
        if parent and await self._ask("maven_parent_manages", *parent, package):
            return {}
        return found

    async def fixed_version(self, texts: dict | None, fix: PackageFix) -> str | None:
        """The version the manifest gives the package, when it has the fix. A
        package it does not declare has the version its carrier brings."""
        versions = _versions(texts, self._request.kind, fix)
        if not versions and texts and self._request.kind == "maven":
            try:
                versions = list((await self._brought(texts, fix.package)).values())
            except UNPARSEABLE:
                return None
        if versions and all(fix.is_fixed_by(version) for version in versions):
            return versions[0]
        return None

    async def carried_by(self, base: dict[str, str], fix: PackageFix, version: str, family: list[str]) -> list[str]:
        """The family members that fix an undeclared package by being raised."""
        if self._request.kind != "maven" or not family or _versions(base, "maven", fix):
            return []
        brought = await self._brought(base, fix.package, version)
        return [name for name in family if brought.get(name) == version]


def _mentions(pull: dict, fix: PackageFix) -> bool:
    text = f"{pull['title']}\n{pull['body']}\n{pull['head_ref']}".lower()
    return any(cve.lower() in text for cve in fix.ids) or fix.package.split(":")[-1].lower() in text


def _versions(texts: dict | None, kind: str, fix: PackageFix) -> list[str]:
    if not texts:
        return []
    try:
        return pinned_versions(texts, kind, fix.package)
    except UNPARSEABLE:
        return []


def _written(texts: dict[str, str], kind: str, fix: PackageFix) -> str:
    """The lines in which a branch fixes the package: its own entry, or the
    one that brings it along."""
    names = [fix.package]
    if kind == "maven" and not _versions(texts, kind, fix):
        names = list(carriers(texts, fix.package)) or names
    return "\n".join(filter(None, (excerpt(texts, name) for name in names)))


async def _pull_version(
    repository: Repository, request: CveRequest, pull: dict, fix: PackageFix, base: dict | None
) -> str | None:
    """The fixed version a pull request brings, read from its own head commit.
    None when it does not fix the package or splits the package's family."""
    texts = await repository.manifest(pull["head_sha"], pull["head_repo"])
    version = await repository.fixed_version(texts, fix)
    if version and base:
        members = await repository.family_members(base, fix, version)
        if family_stragglers(base, texts, request.kind, fix.package, version, fix.current_version, members):
            return None
    return version


async def _open_fix(repository: Repository, request: CveRequest, branch: str, fix: PackageFix) -> tuple[dict, str] | None:
    base = await repository.manifest(branch)
    for pull in await repository.pulls(branch, "open"):
        if _mentions(pull, fix):
            version = await _pull_version(repository, request, pull, fix, base)
            if version:
                return pull, version
    return None


async def _choose_version(repository: Repository, request: CveRequest, fix: PackageFix) -> tuple[str, str | None, list, str]:
    """(version, branch it was taken from, what each reference branch has, an
    excerpt of how that branch wrote it)."""
    chosen, source, example = fix.advised_version, None, ""
    states = []
    order, count_open = reference_order(request.branch)
    for names in order:
        for branch in names:
            texts = await repository.manifest(branch)
            if texts is None:
                continue
            version = await repository.fixed_version(texts, fix)
            state = {"branch": branch, "state": "merged" if version else "not_fixed", "version": version, "pr": None}
            if not version and count_open:
                found = await _open_fix(repository, request, branch, fix)
                if found:
                    pull, version = found
                    texts = await repository.manifest(pull["head_sha"], pull["head_repo"])
                    state.update(state="open_pr", version=version, pr=pull["url"])
            states.append(state)
            if version and source is None:
                chosen, source, example = version, branch, _written(texts, request.kind, fix)
            break
    return chosen, source, states, example


async def covering_pull(
    repository: Repository, request: CveRequest, fix: PackageFix, target: str, must_match: bool
) -> tuple[dict | None, list[dict]]:
    """(the open pull request that already delivers this fix, open ones that
    touch the package but do not). Judged by content, whoever opened it."""
    base = await repository.manifest(request.branch)
    incomplete = []
    for pull in await repository.pulls(request.branch, "open"):
        if not _mentions(pull, fix):
            continue
        if request.kind in UNPINNED_KINDS:
            if all(cve.lower() in f"{pull['title']} {pull['body']}".lower() for cve in fix.ids):
                return pull, []
            continue
        version = await _pull_version(repository, request, pull, fix, base)
        if version and (version == target or not must_match):
            return pull, []
        incomplete.append(pull)
    return None, incomplete


@per_group
async def run(ctx: StepContext) -> dict:
    request = parse_request(ctx.config)
    repository = Repository(ctx, request)
    current = await repository.manifest(request.branch)
    if current is None:
        raise RuntimeError(f"triage: {request.manifest} does not exist on {request.branch} of {request.slug}")

    index, groups = current_index(ctx.results), related_groups(request)
    report, packages, incomplete, rejected = [], [], {}, {}
    for fix in groups[index] if index < len(groups) else []:
        entry = {
            "package": fix.package, "cves": fix.ids, "severity": fix.severity,
            "current_version": ", ".join(_versions(current, request.kind, fix)) or fix.current_version,
        }
        done = await repository.fixed_version(current, fix)
        if done:
            report.append({**entry, "status": "already_fixed", "target_version": done})
            continue
        target, source, states, example = await _choose_version(repository, request, fix)
        entry["target_version"] = target
        covered, partial = await covering_pull(repository, request, fix, target, must_match=source is not None)
        if covered:
            report.append({**entry, "status": "open_pr", "pr": covered["url"]})
            continue
        for pull in partial:
            incomplete[pull["number"]] = pull["url"]
        for pull in await repository.pulls(request.branch, "closed"):
            if not pull["merged"] and _mentions(pull, fix):
                rejected[pull["number"]] = pull["url"]
        family = await repository.family_members(current, fix, target)
        report.append({**entry, "status": "to_fix", **({"moved_together": family} if family else {})})
        packages.append({
            "package": fix.package, "ids": fix.ids, "severity": fix.severity, "target_version": target,
            "version_source": source, "branches": states, "example": example,
            "current_version": fix.current_version,
            "family": family,
            "carried_by": await repository.carried_by(current, fix, target, family),
        })
    for carried in (item["package"] for item in packages if item["carried_by"]):
        for item in packages:
            # That branch pins what does not need a pin; it is no example to follow.
            if f">{carried.split(':')[-1]}<" in item["example"]:
                item["example"] = ""
    if index:
        report = ctx.results["triage"]["report"]["findings"] + report
    else:
        report += [{"cves": [cve], "status": "no_fix_released"} for cve in request.unfixable]

    return {
        "status": "fix_needed" if packages else "nothing_to_fix",
        "branch": request.branch,
        "manifest": request.manifest,
        "kind": request.kind,
        "packages": packages,
        "incomplete_prs": list(incomplete.values()),
        "closed_prs": list(rejected.values())[:5],
        "report": {"repo": request.slug, "branch": request.branch, "manifest": request.manifest, "findings": report},
    }


def nothing_to_fix(ctx: StepContext) -> bool:
    return ctx.results["triage"]["status"] == "nothing_to_fix"
