"""Turns the `cve` block of a request into validated values.

The block is the event the CVE scan pipeline already stores in InsightFinder
(repo, branch, manifest, cves[]). Its values end up in git arguments, API paths
and a model's instruction, so each one is checked against the shape it must
have, and free text such as an advisory title is never passed on."""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .manifests import KINDS, kind_for, normalize
from .versions import choose_fixed, highest, remediates, split_fixed

PRODUCTION_BRANCHES = ("dev", "main", "master")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_PATH = re.compile(r"[A-Za-z0-9_.@-]+(?:/[A-Za-z0-9_.@-]+)*")
_PACKAGE = re.compile(r"[A-Za-z0-9@][A-Za-z0-9@._:/+-]{0,254}")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+:~_-]{0,99}")
_ID = re.compile(r"(?:CVE-\d{4}-\d{4,}|GHSA(?:-[a-z0-9]{4}){3})", re.IGNORECASE)


class InvalidRequest(ValueError):
    """The request cannot be acted on, however often it is retried."""


@dataclass(frozen=True)
class PackageFix:
    package: str
    current_version: str
    findings: tuple[tuple[str, str, str], ...]  # (id, severity, fixed_version)

    @property
    def ids(self) -> list[str]:
        return sorted({finding[0] for finding in self.findings})

    @property
    def severity(self) -> str:
        order = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
        present = {finding[1] for finding in self.findings}
        return next((level for level in order if level in present), "UNKNOWN")

    def is_fixed_by(self, version: str) -> bool:
        return all(remediates(version, fixed) for _, _, fixed in self.findings)

    @property
    def advised_version(self) -> str:
        choice = highest([choose_fixed(self.current_version, fixed) for _, _, fixed in self.findings])
        if self.is_fixed_by(choice):
            return choice
        return highest([release for _, _, fixed in self.findings for release in split_fixed(fixed)])


@dataclass(frozen=True)
class CveRequest:
    repo_url: str
    slug: str
    branch: str
    manifest: str
    kind: str
    fixes: tuple[PackageFix, ...]
    unfixable: tuple[str, ...]  # ids with no released fix


def _checked(value, pattern: re.Pattern, what: str) -> str:
    text = str(value or "").strip()
    if not pattern.fullmatch(text) or ".." in text:
        raise InvalidRequest(f"cve request: {what} is missing or malformed: {text[:120]!r}")
    return text


def _slug(url: str) -> str:
    parts = urlsplit(url)
    slug = parts.path.strip("/").removesuffix(".git")
    if parts.scheme != "https" or parts.netloc.lower() != "github.com" or slug.count("/") != 1:
        raise InvalidRequest("cve request: repo.url must be https://github.com/<owner>/<repository>")
    return _checked(slug, _PATH, "repo.url")


def parse_request(config: dict) -> CveRequest:
    block = config.get("cve")
    if not isinstance(block, dict):
        raise InvalidRequest("cve request: the config DataPart has no `cve` block")
    repo = config.get("repo") or {}
    slug = _slug(repo.get("url") or "")
    if not repo.get("pat"):
        raise InvalidRequest("cve request: repo.pat is required to read and open pull requests")
    # The event names its repository too. A mismatch means the caller paired
    # the finding with the wrong credentials entry; never patch that repository.
    named = block.get("repo")
    if named and _slug(named).lower() != slug.lower():
        raise InvalidRequest(f"cve request: the findings are for {_slug(named)}, but repo.url is {slug}")

    branch = _checked(block.get("branch"), _BRANCH, "cve.branch")
    path = _checked(block.get("manifest"), _PATH, "cve.manifest")
    kind = block.get("kind") or kind_for(path)
    if kind not in KINDS:
        raise InvalidRequest(f"cve request: unknown cve.kind {kind!r}; expected one of {', '.join(KINDS)}")

    grouped: dict[str, dict] = {}
    unfixable: list[str] = []
    for item in block.get("cves") or []:
        cve = _checked(item.get("cve"), _ID, "cves[].cve")
        package = _checked(item.get("package"), _PACKAGE, "cves[].package")
        fixed = str(item.get("fixed_version") or "").strip()
        if not fixed or fixed.lower() == "none":
            unfixable.append(cve)
            continue
        for release in split_fixed(fixed):
            _checked(release, _VERSION, "cves[].fixed_version")
        current = str(item.get("current_version") or "").strip()
        if current:
            _checked(current, _VERSION, "cves[].current_version")
        entry = grouped.setdefault(package, {"current": current, "findings": []})
        finding = (cve, str(item.get("severity") or "UNKNOWN").upper(), fixed)
        if finding not in entry["findings"]:
            entry["findings"].append(finding)
    if not grouped and not unfixable:
        raise InvalidRequest("cve request: cve.cves is empty")

    return CveRequest(
        repo_url=repo["url"], slug=slug, branch=branch, manifest=normalize(path, kind), kind=kind,
        fixes=tuple(PackageFix(name, e["current"], tuple(e["findings"])) for name, e in sorted(grouped.items())),
        unfixable=tuple(sorted(set(unfixable))),
    )


def reference_order(branch: str) -> tuple[list[tuple[str, ...]], bool]:
    """Which branches decide the version, nearest first, and whether their
    open pull requests count. Each entry is a group of names of which a
    repository has one.

    Fixes move test -> staging -> production, so an upper branch takes what the
    branch below it already has. test itself, the lowest, only catches up with
    a version that is merged above it. Any other branch is a customer release
    and follows production."""
    if branch == "test":
        return [("staging",), PRODUCTION_BRANCHES], False
    if branch == "staging":
        return [("test",)], True
    if branch in PRODUCTION_BRANCHES:
        return [("staging",), ("test",)], True
    return [PRODUCTION_BRANCHES], True
