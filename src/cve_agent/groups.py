"""One pull request fixes one group of related packages.

Unrelated upgrades in one pull request can only be merged, or reverted,
together. The steps from `triage` to `publish_pr` therefore run once per group;
`next_group` sends the run back to `triage` while groups remain."""

import functools

from common.capabilities_base import StepContext

from .manifests import family_of
from .request import CveRequest, PackageFix, parse_request

_SEVERITY = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")


def _namespace(package: str, kind: str) -> str | None:
    if kind in ("maven", "imagejar"):
        return package.split(":", 1)[0]
    return package.split("/", 1)[0] if kind == "npm" and package.startswith("@") else None


def _related(left: PackageFix, right: PackageFix, kind: str) -> bool:
    if set(left.ids) & set(right.ids):
        return True
    if kind in ("maven", "imagejar") and family_of(left.package) and family_of(left.package) == family_of(right.package):
        return True
    space = _namespace(left.package, kind)
    # A shared group alone proves nothing: commons-text and commons-csv have one.
    return bool(space) and space == _namespace(right.package, kind) and (
        left.current_version == right.current_version != "" or left.advised_version == right.advised_version)


def related_groups(request: CveRequest) -> list[list[PackageFix]]:
    """The packages to fix, split into groups that belong in one pull request,
    most severe first. The OS packages of an image are one upgrade command."""
    if request.kind == "dockerfile":
        return [list(request.fixes)] if request.fixes else []
    groups: list[list[PackageFix]] = []
    for fix in request.fixes:
        joined = [group for group in groups if any(_related(fix, other, request.kind) for other in group)]
        groups = [group for group in groups if group not in joined]
        groups.append([other for group in joined for other in group] + [fix])
    return sorted((sorted(group, key=lambda fix: fix.package) for group in groups),
                  key=lambda group: (min(_SEVERITY.index(fix.severity) for fix in group), group[0].package))


def current_index(results: dict) -> int:
    return (results.get("next_group") or {}).get("next", 0)


def of_current_group(results: dict, name: str) -> dict:
    """A step's result, or {} when it is left over from an earlier group. The
    workflow writes the result of an interrupted `verify` itself, without the
    group's number; it belongs to the edit it was checking."""
    result, index = results.get(name) or {}, current_index(results)
    if name == "verify" and "group" not in result:
        return result if of_current_group(results, "generate_change") else {}
    return result if result.get("group", 0) == index else {}


def per_group(step):
    """Marks a step's result with the group it was made for."""
    @functools.wraps(step)
    async def run(ctx: StepContext) -> dict:
        return {**await step(ctx), "group": current_index(ctx.results)}
    return run


def several_groups(ctx: StepContext) -> bool:
    """Whether this run has other groups to go on with when one fails."""
    return len(related_groups(parse_request(ctx.config))) > 1
