"""One pull request per group of related packages: the grouping, and whole runs
through the real workflow with the real steps and stand-in tools."""

import sys
import uuid
from pathlib import Path

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import common.orchestration.activities as activities  # noqa: E402
from common.capabilities_base import StepContext, StepRefused  # noqa: E402
from common.capabilities_registry import get_capability  # noqa: E402
from common.orchestration.workflow import AriAgentWorkflow  # noqa: E402
from cve_agent.capabilities import generate_change, respond  # noqa: E402
from cve_agent.groups import of_current_group, related_groups  # noqa: E402
from cve_agent.manifests import changed_elsewhere  # noqa: E402
from cve_agent.request import parse_request  # noqa: E402
from test_cve_capabilities import REPO, cve_kind  # noqa: E402, F401
from test_cve_manifests import pom  # noqa: E402


def _finding(package, cve, current="1.0.0", fixed="1.0.1", severity="HIGH"):
    return {"cve": cve, "severity": severity, "package": package, "current_version": current, "fixed_version": fixed}


def _config(*findings, manifest="requirements.txt", **options):
    return {"repo": {"url": REPO, "pat": "ghp_x"}, "llm": {"provider": "anthropic", "api_key": "k", "model": "m"},
            "options": options,
            "cve": {"repo": REPO, "branch": "test", "manifest": manifest, "cves": list(findings)}}


def _names(config):
    return [[fix.package for fix in group] for group in related_groups(parse_request(config))]


# --- grouping --------------------------------------------------------------

def test_unrelated_packages_are_apart_and_the_most_severe_comes_first():
    # insightfinder/cron test, 2026-12-29: one pull request used to carry all three.
    assert _names(_config(
        _finding("aiohttp", "CVE-2026-111064"), _finding("aiohttp", "CVE-2026-111066"),
        _finding("certifi", "CVE-2026-144304", severity="CRITICAL"), _finding("oauthlib", "CVE-2026-49272"),
    )) == [["certifi"], ["aiohttp"], ["oauthlib"]]


@pytest.mark.parametrize("left, right, together", [
    # A shared advisory: the two Jackson generations.
    (("com.fasterxml.jackson.core:jackson-core", "CVE-2026-0001", "2.21.8", "2.21.10"),
     ("tools.jackson.core:jackson-core", "CVE-2026-0001", "3.1.8", "3.1.10"), True),
    # A listed family, fixed at different versions.
    (("io.netty:netty-codec", "CVE-2026-0001", "4.1.1", "4.1.3"),
     ("io.netty:netty-handler", "CVE-2026-0002", "4.1.1", "4.1.2"), True),
    # One release of one project.
    (("org.acme:core", "CVE-2026-0001", "1.1.97", "1.2.12"), ("org.acme:pdf", "CVE-2026-0002", "1.1.97", "1.2.13"), True),
    # The same Maven group, but separate projects.
    (("org.apache.commons:commons-text", "CVE-2026-0001", "1.9", "1.10.0"),
     ("org.apache.commons:commons-csv", "CVE-2026-0002", "1.8", "1.9.0"), False),
    (("org.acme:core", "CVE-2026-0001", "", "1.2"), ("org.acme:pdf", "CVE-2026-0002", "", "1.3"), False),
    (("org.springdoc:common", "CVE-2026-0001", "3.1.1", "3.3.1"),
     ("org.other:common", "CVE-2026-0002", "3.1.1", "3.3.1"), False),
])
def test_what_belongs_together(left, right, together):
    groups = _names(_config(_finding(*left), _finding(*right), manifest="pom.xml"))
    assert len(groups) == (1 if together else 2)


def test_a_package_can_join_two_groups():
    groups = _names(_config(_finding("a", "CVE-2026-0001"), _finding("b", "CVE-2026-0002"),
                            _finding("c", "CVE-2026-0001"), _finding("c", "CVE-2026-0002")))
    assert groups == [["a", "b", "c"]]


def test_the_os_packages_of_an_image_are_one_upgrade():
    assert len(_names(_config(_finding("libc6", "CVE-2026-0001"), _finding("login", "CVE-2026-0002"),
                              manifest="app/Dockerfile"))) == 1


def test_an_npm_scope_needs_a_shared_version_too():
    def groups(fixed):
        return _names(_config(_finding("@angular/core", "CVE-2026-0001"),
                              _finding("@angular/common", "CVE-2026-0002", "0.9.0", fixed), manifest="package.json"))
    assert (len(groups("1.0.1")), len(groups("2.0.0"))) == (1, 2)


def test_a_result_of_an_earlier_group_is_not_read_as_this_ones():
    results = {"next_group": {"next": 1}, "generate_change": {"group": 0, "status": "changed"},
               "verify": {"status": "inconclusive", "failure": "killed"}}
    assert of_current_group(results, "generate_change") == {}
    assert of_current_group(results, "verify") == {}
    results["generate_change"]["group"] = 1
    assert of_current_group(results, "verify")["failure"] == "killed"


def _elsewhere(before, after, kind, package, target, family=()):
    return changed_elsewhere(before, after, kind, [{"package": package, "target_version": target, "family": list(family)}])


def test_an_edit_may_change_nothing_but_its_group():
    # insightfinder/cron pull request 32: certifi, with a line about oauthlib copied from main.
    before = {"requirements.txt": "requests\nurllib3>=2.6.0"}
    good = "requests\nurllib3>=2.6.0\n# CVE-2026-144304\ncertifi>=2026.10.19\n"
    assert _elsewhere(before, {"requirements.txt": good}, "pip", "Certifi", "2026.10.19") == []
    bad = {"requirements.txt": good + "oauthlib>=4.0.0\n"}
    assert _elsewhere(before, bad, "pip", "certifi", "2026.10.19") == ["oauthlib"]
    triage = {"kind": "pip", "manifest": "requirements.txt", "packages": [
        {"package": "certifi", "ids": ["CVE-2026-144304"], "target_version": "2026.10.19", "family": [],
         "current_version": "", "example": ""}]}
    problems = generate_change.check_change(triage, before, bad, ["requirements.txt"], "")
    assert len(problems) == 1 and problems[0].endswith(": oauthlib")
    assert _elsewhere(before, {"requirements.txt": good.replace("requests\n", "")}, "pip", "certifi", "x") == ["requests"]


def _pom(chroma="1.5.4-beta11", langchain="0.35.0", extra=""):
    entry = "<dependency><groupId>{}</groupId><artifactId>{}</artifactId><version>{}</version></dependency>".format
    return {"pom.xml": f"<project><properties><lc>{langchain}</lc></properties><dependencies>"
            + entry("dev.langchain4j", "langchain4j", "${lc}") + entry("dev.langchain4j", "langchain4j-ollama", "${lc}")
            + entry("dev.langchain4j", "langchain4j-chroma", chroma) + extra + "</dependencies></project>"}


def test_a_neighbour_with_its_own_releases_is_not_dragged_along():
    # insightfinder/InfrastructureCore test, 2026-12-30: chroma was set to a release that does not exist.
    args = ("maven", "dev.langchain4j:langchain4j-ollama", "1.11.14", ["dev.langchain4j:langchain4j"])
    assert _elsewhere(_pom(), _pom(langchain="1.11.14"), *args) == []
    assert _elsewhere(_pom(), _pom("1.11.14", "1.11.14"), *args) == ["dev.langchain4j:langchain4j-chroma"]
    bom = "<dependency><groupId>dev.langchain4j</groupId><artifactId>langchain4j-bom</artifactId><version>1.11.14</version></dependency>"
    assert _elsewhere(_pom(), _pom(langchain="1.11.14", extra=bom), *args) == []


def test_a_listed_family_may_move_in_any_form():
    before, after = pom(), pom("2.23.1", "2.23.1", "2.23")
    assert _elsewhere(before, after, "maven", "com.fasterxml.jackson.core:jackson-core", "2.23.1") == []


def test_npm_overrides_are_read_by_package():
    before = {"package.json": '{"dependencies": {"a": "^1.0.0", "@s/b": "1.0.0"}}'}
    after = {"package.json": '{"dependencies": {"a": "^1.0.0", "@s/b": "1.0.0"}, "pnpm": {"overrides": {"x>lodash": "4.18.0", "@s/b@<2": "2.0.0"}}}'}
    assert _elsewhere(before, after, "npm", "lodash", "4.18.0") == ["@s/b"]


def test_go_modules_raised_by_tidy_are_accepted():
    before, after = {"go.mod": "require golang.org/x/sys v0.49.0"}, {"go.mod": "require golang.org/x/sys v0.50.0"}
    assert _elsewhere(before, after, "gomod", "golang.org/x/net", "0.64.0") == []


# --- whole runs --------------------------------------------------------------

THREE = (_finding("aaa", "CVE-2026-0001"), _finding("bbb", "CVE-2026-0002"), _finding("ccc", "CVE-2026-0003"))
BASE = "aaa==1.0.0\nbbb==1.0.0\nccc==1.0.0\n"


class World:
    """GitHub, git, opencode and the build, reduced to one requirements.txt."""

    def __init__(self, tmp_path, base=BASE, broken=(), refuse=(), crash=(), open_pulls=(), lose=()):
        self.root, self.base = tmp_path, base
        self.broken, self.refuse, self.crash, self.lose = set(broken), set(refuse), set(crash), set(lose)
        self.pulls, self.heads, self.sessions, self.steps = [], {}, [], []
        for number, text in open_pulls:
            self._open(number, text, f"other-{number}", "")

    def _open(self, number, text, branch, body):
        self.heads[f"sha{number}"] = text
        self.pulls.append({"number": number, "url": f"{REPO}/pull/{number}", "title": text, "body": body,
                           "merged": False, "head_ref": branch, "head_sha": f"sha{number}", "head_repo": "acme/app"})

    @staticmethod
    def _text(repo_dir):
        return Path(repo_dir, "requirements.txt").read_text()

    def tools(self, package):
        async def get_file(repo, slug, path, ref):
            return self.base if ref == "test" else self.heads.get(ref)

        async def list_pulls(repo, slug, base, state, pages=1):
            return list(self.pulls) if (base, state) == ("test", "open") else []

        async def clone(repo, ref, workspace):
            path = Path(workspace, "repo")
            path.mkdir(parents=True)
            (path / "requirements.txt").write_text(self.base)
            return str(path), ref

        async def opencode(ctx, instruction, continue_session=None):
            self.sessions.append((package, continue_session))
            if package in self.crash:
                raise RuntimeError(f"opencode exited 1 on {package}")
            version = "9.9.9" if package in self.refuse else "1.0.1"
            path = Path(ctx.repo_dir, "requirements.txt")
            cve = ctx.results["triage"]["packages"][0]["ids"][0]
            kept = [line for line in path.read_text().splitlines() if package not in line and cve not in line]
            path.write_text("\n".join([*kept, f"# {cve}", f"{package}=={version}"]) + "\n")
            return {"text": "", "trace": {}}

        async def build(url, repo_dir, manifest, kind, timeout):
            if package in self.lose:
                raise RuntimeError("worker lost")
            bad = f"{package}==1.0.1" in self._text(repo_dir) and package in self.broken
            return {"status": "error" if bad else "ok", "command": "build", "output": f"app.py:3: {package} broke"}

        async def baseline(repo_dir):
            path = Path(repo_dir).parent / "baseline"
            path.mkdir(exist_ok=True)
            (path / "requirements.txt").write_text(self.base)
            return str(path)

        async def create_pr(repo, slug, title, body, branch, base):
            number = 100 + len(self.pulls)
            self._open(number, self.pushed[branch], branch, body)
            self.pulls[-1]["title"] = title
            return {"url": f"{REPO}/pull/{number}", "branch": branch}

        self.pushed = getattr(self, "pushed", {})

        async def push(repo_dir, repo, branch):
            assert branch not in self.pushed
            self.pushed[branch] = self._text(repo_dir)

        async def value(result, *_args):
            return result

        def fixed(result):
            return lambda *args: value(result)

        return {
            "github_get_file": get_file, "github_list_pulls": list_pulls, "maven_release_time": fixed(None),
            "repo_cache_and_clone": clone, "git_set_origin": fixed(None), "opencode": opencode,
            "git_file_at_head": fixed(self.base), "refresh_lock": fixed(None), "git_untracked_files": fixed([]),
            "git_intent_to_add": fixed(None), "git_changed_files": fixed(["requirements.txt"]), "git_diff": fixed(""),
            "build_project": build, "add_baseline": baseline, "remove_baseline": fixed(None),
            "git_head_subject": fixed(""), "git_add": fixed(None), "git_commit": fixed(None), "git_push": push,
            "github_create_pr": create_pr,
        }


async def _run(world, config, monkeypatch):
    monkeypatch.setattr(generate_change, "merge_traces", lambda a, b: a)

    @activity.defn(name="execute_step")
    async def execute_step(payload):
        world.steps.append(payload["capability"])
        packages = payload["results"].get("triage", {}).get("packages") or [{"package": ""}]
        ctx = StepContext(request_id="abcdef1234", workspace=payload["workspace"], prompt="", config=payload["config"],
                          capability=payload["capability"], params=payload["params"], results=payload["results"],
                          tools=world.tools(packages[0]["package"]), attempt=activity.info().attempt)
        try:
            return await get_capability(payload["capability"]).load_run()(ctx)
        except StepRefused as exc:
            raise activities.ApplicationError(str(exc), type="StepRefused", non_retryable=True) from exc

    @activity.defn(name="prepare_workspace")
    async def prepare(request_id):
        return str(world.root)

    @activity.defn(name="cleanup_workspace")
    async def cleanup(request_id):
        return None

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="q", workflows=[AriAgentWorkflow], activities=[
                prepare, activities.plan_task, execute_step, cleanup, activities.resolve_artifacts]):
            return await env.client.execute_workflow(
                AriAgentWorkflow.run, {"prompt": "", "history": [], "config": config, "confirmed_action": None},
                id=f"test-{uuid.uuid4()}", task_queue="q")


@pytest.mark.asyncio
async def test_each_group_gets_a_pull_request_with_only_its_own_change(cve_kind, tmp_path, monkeypatch):  # noqa: F811
    world = World(tmp_path)
    result = await _run(world, _config(*THREE), monkeypatch)
    assert result["status"] == "completed"
    assert [group["status"] for group in result["fixes"]["groups"]] == ["opened"] * 3
    assert len(world.pushed) == 3
    for name, text in zip(("aaa", "bbb", "ccc"), world.pushed.values()):
        assert [other for other in ("aaa", "bbb", "ccc") if f"{other}==1.0.1" in text] == [name]
    assert all(continued is False for _, continued in world.sessions)
    assert result["pull_request"]["url"].endswith("/100")
    assert len(result["cve_report"]["findings"]) == 3
    assert result["message"].startswith("Opened 3 pull requests") and "Not reached" not in result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble, builds, sessions", [("broken", 4, [False, True]), ("refuse", 2, [False, True, True]),
                                                        ("crash", 2, [False, False])])
async def test_a_group_that_fails_does_not_stop_the_others(cve_kind, tmp_path, monkeypatch, trouble, builds, sessions):  # noqa: F811
    world = World(tmp_path, **{trouble: ["bbb"]})
    result = await _run(world, _config(*THREE), monkeypatch)
    assert result["status"] == "completed"
    assert [group["status"] for group in result["fixes"]["groups"]] == ["opened", "failed", "opened"]
    assert [continued for name, continued in world.sessions if name == "bbb"] == sessions
    assert "1 of the 3 groups could not be fixed" in result["message"] and "- bbb: not fixed." in result["message"]


@pytest.mark.asyncio
async def test_every_group_may_need_a_second_edit(cve_kind, tmp_path, monkeypatch):  # noqa: F811
    # The attempts of `verify` are counted per group, not per run.
    world = World(tmp_path, broken=["aaa", "bbb", "ccc"])
    result = await _run(world, _config(*THREE), monkeypatch)
    assert result["status"] == "failed" and not world.pushed
    assert world.steps.count("generate_change") == 6
    assert result["message"].startswith("No pull request was opened. 3 of the 3 groups could not be fixed.")


@pytest.mark.asyncio
async def test_a_build_that_is_lost_is_marked_and_the_run_goes_on(cve_kind, tmp_path, monkeypatch):  # noqa: F811
    world = World(tmp_path, lose=["aaa"])
    result = await _run(world, _config(*THREE), monkeypatch)
    assert result["status"] == "completed" and len(world.pushed) == 3
    assert result["fixes"]["groups"][0]["build"]["status"] == "inconclusive"
    assert result["fixes"]["groups"][1]["build"]["status"] == "passed"


@pytest.mark.asyncio
async def test_a_group_that_is_already_covered_is_left_alone(cve_kind, tmp_path, monkeypatch):  # noqa: F811
    world = World(tmp_path, open_pulls=[(7, "aaa==1.0.1\nbbb==1.0.0\nccc==1.0.0\n")])
    result = await _run(world, _config(*THREE), monkeypatch)
    assert [group["packages"] for group in result["fixes"]["groups"]] == [["bbb"], ["ccc"]]
    assert f"already covered by an open pull request, {REPO}/pull/7" in result["message"]


@pytest.mark.asyncio
async def test_one_group_runs_as_before(cve_kind, tmp_path, monkeypatch):  # noqa: F811
    world = World(tmp_path)
    result = await _run(world, _config(THREE[0]), monkeypatch)
    assert world.steps == ["triage", "clone_repo", "generate_change", "verify", "publish_pr", "respond"]
    assert result["message"].startswith(f"Opened pull request {REPO}/pull/100")
    failed = World(tmp_path / "2", broken=["aaa"])
    assert (await _run(failed, _config(THREE[0]), monkeypatch))["status"] == "failed"


@pytest.mark.asyncio
async def test_approval_asks_for_the_first_group_and_names_the_others(cve_kind, tmp_path, monkeypatch):  # noqa: F811
    result = await _run(World(tmp_path), _config(*THREE, require_approval=True), monkeypatch)
    assert result["status"] == "needs_approval" and result["pending_action"]["title"].count("aaa") == 1
    assert "send the same request again" in result["message"] and "- bbb\n- ccc" in result["message"]


@pytest.mark.asyncio
async def test_a_run_that_stops_says_what_it_did_not_reach():
    results = {"next_group": {"next": 1}, "triage": {"group": 0, "report": {
        "repo": "acme/app", "branch": "test", "manifest": "requirements.txt", "findings": []}},
        "publish_pr": {"group": 0, "status": "opened", "groups": [
            {"packages": ["aaa"], "cves": [], "status": "opened", "pr": f"{REPO}/pull/9"}]}}
    message = (await respond.run(StepContext(
        request_id="r", workspace=".", prompt="", config=_config(*THREE), capability="respond", results=results,
        params={"pipeline_status": "failed", "failure_reason": "pipeline budget exhausted"})))["message"]
    assert message.startswith("Opened 1 pull request,") and "budget exhausted" in message
    assert message.endswith("- bbb\n- ccc")
