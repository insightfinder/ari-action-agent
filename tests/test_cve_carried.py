"""A vulnerable package the pom does not declare is fixed by raising the
declared package of the same release that brings it along."""

import os
import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from common.capabilities_base import StepRefused  # noqa: E402
from cve_agent.capabilities import generate_change, publish_pr, triage, verify  # noqa: E402
from cve_agent.tools import build, maven_central  # noqa: E402
from test_cve_capabilities import CVE, _config, _ctx, _github, _pull  # noqa: E402

GROUP = "org.springdoc"
COMMON, API, UI = (f"{GROUP}:springdoc-openapi-starter-{name}" for name in ("common", "webmvc-api", "webmvc-ui"))
PARENT = "org.springframework.boot:spring-boot-starter-parent"


def _dependency(package, version, extra=""):
    group, artifact = package.split(":")
    return (f"<dependency><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
            f"<version>{version}</version>{extra}</dependency>")


def _exclusion(package):
    group, artifact = package.split(":")
    return (f"<exclusions><exclusion><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
            "</exclusion></exclusions>")


def app(*dependencies, comment=""):
    group, artifact = PARENT.split(":")
    return {"pom.xml": f"<project><parent><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
                       f"<version>4.1.3</version></parent>{comment}<dependencies>{''.join(dependencies)}</dependencies></project>"}


OLD = app(_dependency(UI, "3.1.1"))
RAISED = app(_dependency(UI, "3.3.1"), comment=f"<!-- {CVE} -->")
PINNED = app(_dependency(UI, "3.3.1", _exclusion(COMMON)), _dependency(COMMON, "3.3.1"), comment=f"<!-- {CVE} -->")


def _tools(files, pulls=None, managed=False, brings=lambda version: version):
    async def brought(carrier, version, package):
        return brings(version) if (carrier, package) == (UI, COMMON) else None

    return {"maven_release_time": AsyncMock(return_value=1.0), "maven_brought_version": brought,
            "maven_parent_manages": AsyncMock(return_value=managed), **_github(files, pulls)}


async def _triage(files, branch="test", **kwargs):
    config = _config(branch)
    config["cve"]["cves"] = [{"cve": CVE, "severity": "MEDIUM", "package": COMMON, "current_version": "3.1.1",
                              "fixed_version": "3.3.1"}]
    return await triage.run(_ctx("triage", config, **_tools(files, **kwargs)))


# --- triage ------------------------------------------------------------------

@pytest.mark.asyncio
async def test_raising_the_carrier_is_the_whole_plan():
    plan = await _triage({"test": OLD})
    assert plan["packages"][0]["carried_by"] == [UI]
    instruction = generate_change._instruction(plan, None)
    assert f"{UI} brings it along" in instruction and f"no <exclusion> for {COMMON}" in instruction
    assert "Released together" not in instruction


@pytest.mark.asyncio
@pytest.mark.parametrize("files, kwargs", [
    ({"test": OLD}, {"managed": True}),
    ({"test": OLD}, {"brings": lambda version: "3.1.1"}),
    ({"test": app(_dependency(UI, "3.1.1", _exclusion(COMMON)))}, {}),
    ({"test": app(_dependency(UI, "3.1.1"), _dependency(COMMON, "3.1.1"))}, {}),
])
async def test_a_carrier_that_cannot_fix_it_leaves_the_old_way(files, kwargs):
    plan = await _triage(files, **kwargs)
    assert plan["status"] == "fix_needed" and plan["packages"][0]["carried_by"] == []


@pytest.mark.asyncio
async def test_a_fix_written_without_an_entry_is_recognized():
    assert (await _triage({"test": RAISED}))["status"] == "nothing_to_fix"
    covered = await _triage({"test": OLD, "sha7": RAISED}, pulls={("test", "open"): [_pull(7, f"Fix {CVE}", "sha7")]})
    assert covered["report"]["findings"][0]["status"] == "open_pr"
    staging = await _triage({"staging": OLD, "test": RAISED}, branch="staging")
    assert staging["packages"][0]["version_source"] == "test"


@pytest.mark.asyncio
async def test_a_version_the_parent_sets_is_not_taken_from_the_carrier():
    assert (await _triage({"test": RAISED}, managed=True))["status"] == "fix_needed"


@pytest.mark.asyncio
@pytest.mark.parametrize("source, shown", [(RAISED, True), (PINNED, False)])
async def test_a_branch_that_pins_it_is_not_shown_as_the_example(source, shown):
    plan = await _triage({"staging": OLD, "test": source}, branch="staging")
    assert plan["packages"][0]["carried_by"] == [UI]
    assert bool(plan["packages"][0]["example"]) == shown


# --- the check after the edit --------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("after, problem", [
    (RAISED, None),
    (PINNED, "Remove the entry"),
    (app(_dependency(UI, "3.3.1", _exclusion(COMMON)), comment=f"<!-- {CVE} -->"), "Remove the <exclusion>"),
    (app(_dependency(UI, "3.2.0"), comment=f"<!-- {CVE} -->"), f"{UI} must be exactly 3.3.1"),
    (app(comment=f"<!-- {CVE} -->"), f"{UI} must be exactly 3.3.1"),
])
async def test_only_the_carrier_may_change(after, problem):
    problems = generate_change.check_change(await _triage({"test": OLD}), OLD, after, ["pom.xml"], "")
    assert problem in " ".join(problems) if problem else problems == []


async def _edit(tmp_path, results, after):
    (tmp_path / "pom.xml").write_text(OLD["pom.xml"])
    said = []

    async def opencode(ctx, instruction, continue_session=None):
        said.append(instruction)
        (tmp_path / "pom.xml").write_text(after["pom.xml"])
        return {"text": "", "trace": {}}

    result = await generate_change.run(_ctx(
        "generate_change", results={"clone_repo": {"cloned_path": str(tmp_path)}, **results}, opencode=opencode,
        git_file_at_head=AsyncMock(return_value=OLD["pom.xml"]), refresh_lock=AsyncMock(return_value=None),
        git_untracked_files=AsyncMock(return_value=[]), git_intent_to_add=AsyncMock(),
        git_changed_files=AsyncMock(return_value=["pom.xml"]), git_diff=AsyncMock(return_value="")))
    return result, said


@pytest.mark.asyncio
async def test_what_maven_does_not_move_is_pinned_in_the_second_edit(tmp_path):
    plan = await _triage({"test": OLD})
    first, _ = await _edit(tmp_path, {"triage": plan}, RAISED)
    assert first["carried"] == {COMMON: [UI]}
    checked = await _verify(plan, first, {COMMON: ["3.1.1"]})
    assert checked["status"] == "failed" and checked["not_carried"] == [COMMON]
    second, said = await _edit(tmp_path, {"triage": plan, "generate_change": first, "verify": checked}, PINNED)
    assert second["status"] == "changed" and second["carried"] == {}
    assert "Maven still uses" in said[0] and "no <exclusion>" not in said[0]


# --- what Maven uses -----------------------------------------------------------

async def _verify(plan, change, resolved, status="ok"):
    return await verify.run(_ctx(
        "verify", results={"triage": plan, "generate_change": change, "clone_repo": {"cloned_path": os.getcwd()}},
        build_project=AsyncMock(return_value={"status": status, "command": "mvn", "output": ""}),
        resolved_versions=AsyncMock(return_value=resolved), add_baseline=AsyncMock(return_value="/b"),
        remove_baseline=AsyncMock()))


@pytest.mark.asyncio
@pytest.mark.parametrize("resolved, sentence", [({COMMON: ["3.3.1"]}, "Maven now uses 3.3.1"), (None, None)])
async def test_the_pull_request_says_what_maven_uses(resolved, sentence):
    plan = await _triage({"test": OLD})
    change = {"status": "changed", "changed_files": ["pom.xml"], "carried": {COMMON: [UI]}}
    checked = await _verify(plan, change, resolved)
    assert checked["status"] == "passed"
    body = publish_pr.pull_body(_ctx("publish_pr", results={"triage": plan, "generate_change": change, "verify": checked}))
    assert f"It comes with `{UI}`, which is raised to 3.3.1." in body and "as one release" not in body
    assert (sentence in body) if sentence else "Maven now uses" not in body


@pytest.mark.asyncio
async def test_the_versions_are_read_from_the_dependency_tree(tmp_path, monkeypatch):
    out = (f"[INFO] com.acme:app:jar:1.0\n[INFO] \\- {UI}:jar:3.3.1:compile\n"
           f"[INFO]    \\- {COMMON}:jar:3.3.1:compile\n[INFO]    \\- {COMMON}:jar:tests:3.1.1:test\n")
    answer = [(0, out, "")]

    async def run(cwd, *command, timeout, env=None, home=None):
        assert command[3:] == ("dependency:tree", f"-Dincludes={COMMON},{API}")
        return answer[0]

    class Home:
        async def __aenter__(self):
            return str(tmp_path)

        async def __aexit__(self, *_):
            return None

    monkeypatch.setattr(build, "run", run)
    monkeypatch.setattr(build, "_cache_home", lambda url: Home())
    ask = lambda: build.resolved_versions("u", str(tmp_path), "pom.xml", [COMMON, API], 600)  # noqa: E731
    assert await ask() == {COMMON: ["3.1.1", "3.3.1"], API: []}
    answer[0] = (1, out, "")
    assert await ask() is None


# --- Maven Central ---------------------------------------------------------------

def _central(monkeypatch, poms):
    """`poms`: (package, version) -> body of the pom."""
    read = []

    async def request(client, method, url, *, what, **kwargs):
        read.append(url)
        artifact, version = re.search(r"/([^/]+)/([^/]+)/[^/]+\.pom$", url).groups()
        for (package, released), body in poms.items():
            if (package.split(":")[1], released) == (artifact, version):
                return httpx.Response(200, text=f'<project xmlns="http://maven.apache.org/POM/4.0.0">{body}</project>')
        return httpx.Response(404)
    monkeypatch.setattr(maven_central, "request_with_retry", request)
    monkeypatch.setattr(maven_central, "_kept", {})
    return read


@pytest.mark.asyncio
@pytest.mark.parametrize("last, expected", [
    (_dependency(COMMON, "${project.version}"), "3.3.1"),
    (_dependency(COMMON, "${shared}"), "3.3.0"),
    (_dependency(COMMON, "${project.version}", "<optional>true</optional>"), None),
    (_dependency(COMMON, "${project.version}", "<scope>test</scope>"), None),
    ("", None),
])
async def test_the_version_brought_is_followed_through_the_group(monkeypatch, last, expected):
    family = f"{GROUP}:springdoc-openapi"
    parent = f"<parent><groupId>{GROUP}</groupId><artifactId>springdoc-openapi</artifactId><version>3.3.1</version></parent>"
    read = _central(monkeypatch, {
        (UI, "3.3.1"): f"{parent}<dependencies>{_dependency(API, '${project.version}')}</dependencies>",
        (API, "3.3.1"): f"{parent}<dependencies>{_dependency('org.other:x', '1')}{last}</dependencies>",
        (family, "3.3.1"): "<properties><shared>3.3.0</shared></properties>",
    })
    assert await maven_central.brought_version(UI, "3.3.1", COMMON) == expected
    before = len(read)
    assert await maven_central.brought_version(UI, "3.3.1", COMMON) == expected and len(read) == before


@pytest.mark.asyncio
async def test_a_parent_manages_a_package_itself_or_through_its_bom(monkeypatch):
    boms = "org.springframework.boot:spring-boot-dependencies"
    imported = "<type>pom</type><scope>import</scope>"
    _central(monkeypatch, {
        (PARENT, "4.1.3"): "<parent><groupId>org.springframework.boot</groupId><artifactId>spring-boot-dependencies"
                           "</artifactId><version>4.1.3</version></parent>",
        (boms, "4.1.3"): "<dependencyManagement><dependencies>" + _dependency("a.b:direct", "1")
                         + _dependency("c.d:c-bom", "2", imported) + "</dependencies></dependencyManagement>",
        ("c.d:c-bom", "2"): "<dependencyManagement><dependencies>" + _dependency("c.d.e:inside", "2")
                            + "</dependencies></dependencyManagement>",
    })
    asked = [await maven_central.parent_manages(PARENT, "4.1.3", name) for name in ("a.b:direct", "c.d.e:inside", COMMON)]
    assert asked == [True, True, False]


@pytest.mark.asyncio
async def test_being_blocked_is_not_taken_for_a_release_that_does_not_exist(monkeypatch):
    # Maven Central, 2026-12-31: every pom answered 404 with Retry-After 86164.
    async def request(*args, **kwargs):
        return httpx.Response(404, headers={"Retry-After": "86164"})
    monkeypatch.setattr(maven_central, "request_with_retry", request)
    monkeypatch.setattr(maven_central, "_kept", {})
    for question in (maven_central.release_time(UI, "3.3.1"), maven_central.brought_version(UI, "3.3.1", COMMON),
                     maven_central.parent_manages(PARENT, "4.1.3", COMMON)):
        with pytest.raises(StepRefused, match="86164"):
            await question
