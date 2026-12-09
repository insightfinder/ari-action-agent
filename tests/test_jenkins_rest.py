import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jenkins_agent.tools.jenkins_rest import (  # noqa: E402
    build_state,
    current_activity,
    job_name_from_url,
    job_url,
    matching_builds,
    jobs_named_in,
    list_all_jobs,
    list_mcp_tools,
    stop_build,
    trigger_build,
)

_RealAsyncClient = httpx.AsyncClient

_JENKINS = {
    "base_url": "https://jenkins.test/",
    "auth": {"type": "api_token", "user": "svc", "token": "tok"},
}


def _mock_async_client_factory(handler):
    def factory(**kwargs):
        kwargs.pop("transport", None)
        return _RealAsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    return factory


@pytest.fixture(autouse=True)
def _no_sleeping(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("common.http_retry.asyncio.sleep", no_sleep)


@pytest.mark.asyncio
async def test_list_mcp_tools_reads_the_event_stream_and_follows_the_cursor(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((str(request.url), body["method"], request.headers.get("mcp-session-id")))
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}}, headers={"Mcp-Session-Id": "s1"})
        if body["method"] == "notifications/initialized":
            return httpx.Response(202)
        if not body["params"].get("cursor"):
            page = {"tools": [{"name": "getJob", "annotations": {"readOnlyHint": True}}], "nextCursor": "c2"}
        else:
            page = {"tools": [{"name": "cancelBuild", "annotations": {"destructiveHint": True}}]}
        event = "event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": page}) + "\n\n"
        return httpx.Response(200, text=event, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler)
    )

    tools = await list_mcp_tools(_JENKINS)

    assert [t["name"] for t in tools] == ["getJob", "cancelBuild"]
    assert seen[0][0] == "https://jenkins.test/mcp-server/mcp"
    assert [s[2] for s in seen[1:]] == ["s1", "s1", "s1"]


@pytest.mark.asyncio
async def test_list_mcp_tools_refuses_a_reply_without_a_tool_list(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": {"code": -1}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "result": {}})

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler)
    )

    with pytest.raises(RuntimeError, match="no tool list"):
        await list_mcp_tools(_JENKINS)


@pytest.mark.asyncio
async def test_build_state_reads_building_and_result(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"_class": "x", "building": False, "result": "ABORTED"})

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler)
    )

    state = await build_state(_JENKINS, "CI_Pipelines/Kservectl/Do-Nothing", 9)

    assert state == {"building": False, "result": "ABORTED"}
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/job/CI_Pipelines/job/Kservectl/job/Do-Nothing/9/api/json"


def _trigger_handler(seen, *, defined=("SLEEP_SECONDS", "MESSAGE", "SHOULD_FAIL"), job_status=200, buildable=True):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path.endswith("/crumbIssuer/api/json"):
            return httpx.Response(200, json={"crumbRequestField": "Jenkins-Crumb", "crumb": "c1"})
        if path.endswith("/queue/item/501/api/json"):
            return httpx.Response(200, json={"executable": {"number": 28}})
        if request.method == "POST":
            return httpx.Response(201, headers={"Location": "http://j/queue/item/501/"})
        if job_status != 200:
            return httpx.Response(job_status)
        return httpx.Response(200, json={
            "buildable": buildable,
            "property": [{"parameterDefinitions": [{"name": n} for n in defined]}] if defined else [],
        })

    return handler


@pytest.mark.asyncio
async def test_trigger_build_posts_the_parameters_once_and_reads_the_build_number(monkeypatch):
    seen = []
    monkeypatch.setattr("jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(_trigger_handler(seen)))

    started = await trigger_build(_JENKINS, "CI/Kservectl/Do-Nothing", {"SLEEP_SECONDS": "600", "SHOULD_FAIL": False})

    assert started == {"queue_id": 501, "build_number": 28, "queue_url": "http://j/queue/item/501/"}
    posts = [r for r in seen if r.method == "POST"]
    assert len(posts) == 1
    assert posts[0].url.path == "/job/CI/job/Kservectl/job/Do-Nothing/buildWithParameters"
    assert posts[0].headers["jenkins-crumb"] == "c1"
    assert dict(httpx.QueryParams(posts[0].content.decode())) == {"SLEEP_SECONDS": "600", "SHOULD_FAIL": "false"}


@pytest.mark.asyncio
async def test_trigger_build_refuses_an_unknown_parameter_before_sending_anything(monkeypatch):
    seen = []
    monkeypatch.setattr("jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(_trigger_handler(seen)))

    with pytest.raises(ValueError, match="no parameter.*ENV"):
        await trigger_build(_JENKINS, "CI/Kservectl/Do-Nothing", {"ENV": "staging"})
    assert not [r for r in seen if r.method == "POST"]


@pytest.mark.asyncio
async def test_trigger_build_refuses_a_missing_or_disabled_job(monkeypatch):
    for kwargs, message in (({"job_status": 404}, "does not exist"), ({"buildable": False}, "not buildable")):
        seen = []
        monkeypatch.setattr(
            "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(_trigger_handler(seen, **kwargs))
        )
        with pytest.raises(ValueError, match=message):
            await trigger_build(_JENKINS, "CI/gone", {})
        assert not [r for r in seen if r.method == "POST"]


@pytest.mark.asyncio
async def test_trigger_build_uses_build_for_a_job_without_parameters(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(_trigger_handler(seen, defined=()))
    )

    await trigger_build(_JENKINS, "CI/plain", {})

    assert [r.url.path for r in seen if r.method == "POST"] == ["/job/CI/job/plain/build"]


@pytest.mark.asyncio
async def test_a_trigger_post_is_never_retried(monkeypatch):
    posts = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request)
            return httpx.Response(503)
        if request.url.path.endswith("/crumbIssuer/api/json"):
            return httpx.Response(404)
        return httpx.Response(200, json={"buildable": True, "property": []})

    monkeypatch.setattr("jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler))

    with pytest.raises(httpx.HTTPStatusError):
        await trigger_build(_JENKINS, "CI/plain", {})
    assert len(posts) == 1


def test_job_name_from_url_decodes_nested_folders():
    url = "http://jenkins.example.com:8080/job/NBC%20BIC%20Automation/job/NBC%20Stage%20(Test%20Infra)/18397/"
    assert job_name_from_url("http://172.31.59.47:8080", url) == "NBC BIC Automation/NBC Stage (Test Infra)"


@pytest.mark.asyncio
async def test_current_activity_counts_flyweight_executors_once(monkeypatch):
    """2026-12-04: two NBC builds on one-off executors were reported as
    running by one answer and as idle executors by the next."""
    stage = "http://j.public:8080/job/NBC%20BIC%20Automation/job/NBC%20Stage/18397/"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/computer/api/json":
            return httpx.Response(200, json={"computer": [
                {"displayName": "Built-In Node", "executors": [{"currentExecutable": None}],
                 "oneOffExecutors": [{"currentExecutable": {"url": stage, "number": 18397, "timestamp": 1764529380000}}]},
                {"displayName": "agent1", "executors": [{"currentExecutable": {"url": stage, "number": 18397}}],
                 "oneOffExecutors": []},
            ]})
        return httpx.Response(200, json={"items": [{
            "id": 7, "blocked": True, "buildable": False, "stuck": False,
            "why": "Build #18,397 is already in progress", "inQueueSince": 1764529560000,
            "task": {"name": "NBC Stage", "url": "http://j.public:8080/job/NBC%20BIC%20Automation/job/NBC%20Stage/"},
        }]})

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler)
    )

    activity = await current_activity(_JENKINS)

    assert activity["running"] == [
        {"job": "NBC BIC Automation/NBC Stage", "number": 18397, "node": "Built-In Node", "started": 1764529380000}
    ]
    assert activity["queue"][0]["job"] == "NBC BIC Automation/NBC Stage"
    assert activity["queue"][0]["blocked"] is True


@pytest.mark.asyncio
async def test_matching_builds_finds_running_and_queued_duplicates_only(monkeypatch):
    job = "CI_Pipelines/Kservectl/Do-Nothing"
    params = {"SLEEP_SECONDS": "600", "SHOULD_FAIL": False, "MESSAGE": "hello"}

    def with_params(values):
        return [{"_class": "hudson.model.ParametersAction",
                 "parameters": [{"name": k, "value": v} for k, v in values.items()]}]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/queue/api/json"):
            return httpx.Response(200, json={"items": [
                {"id": 5, "task": {"url": "http://j/job/CI_Pipelines/job/Kservectl/job/Do-Nothing/"},
                 "actions": with_params({"SLEEP_SECONDS": "600", "SHOULD_FAIL": "false", "MESSAGE": "hello"})},
                {"id": 6, "task": {"url": "http://j/job/CI_Pipelines/job/Other/"},
                 "actions": with_params(params)},
            ]})
        return httpx.Response(200, json={"builds": [
            {"number": 14, "building": True, "actions": with_params(params)},
            {"number": 13, "building": True, "actions": with_params({**params, "SLEEP_SECONDS": "30"})},
            {"number": 12, "building": False, "actions": with_params(params)},
        ]})

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler)
    )

    hits = await matching_builds(_JENKINS, job, params)

    assert [(h["where"], h.get("number"), h.get("queue_id")) for h in hits] == [("running", 14, None), ("queued", None, 5)]


def test_job_url_uses_jenkins_nested_job_convention():
    assert job_url("https://jenkins.test/", "folder/sub/build-it") == (
        "https://jenkins.test/job/folder/job/sub/job/build-it"
    )


@pytest.mark.asyncio
async def test_stop_build_attaches_the_crumb_and_posts_to_the_build(monkeypatch):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url), dict(request.headers)))
        if request.method == "GET":
            return httpx.Response(200, json={"crumbRequestField": "Jenkins-Crumb", "crumb": "abc123"})
        return httpx.Response(200)

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler)
    )

    await stop_build(_JENKINS, "deploy/checkout-service", 42)

    method, url, headers = seen[-1]
    assert method == "POST"
    assert url == "https://jenkins.test/job/deploy/job/checkout-service/42/stop"
    assert headers["jenkins-crumb"] == "abc123"
    assert headers["authorization"].startswith("Basic ")


@pytest.mark.asyncio
async def test_a_flaky_crumb_issuer_is_retried_rather_than_losing_the_crumb(monkeypatch):
    attempts = {"get": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            attempts["get"] += 1
            if attempts["get"] == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"crumbRequestField": "Jenkins-Crumb", "crumb": "late"})
        assert request.headers["jenkins-crumb"] == "late"
        return httpx.Response(200)

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler)
    )

    await stop_build(_JENKINS, "job", 1)

    assert attempts["get"] == 2


@pytest.mark.asyncio
async def test_a_transient_502_on_stop_is_retried(monkeypatch):
    attempts = {"post": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(404)  # no crumb issuer; harmless
        attempts["post"] += 1
        return httpx.Response(502) if attempts["post"] == 1 else httpx.Response(200)

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler)
    )

    await stop_build(_JENKINS, "job", 1)

    assert attempts["post"] == 2


@pytest.mark.asyncio
async def test_a_persistent_failure_still_raises(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404) if request.method == "GET" else httpx.Response(500)

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler)
    )

    with pytest.raises(httpx.HTTPStatusError):
        await stop_build(_JENKINS, "job", 1)


@pytest.mark.asyncio
async def test_a_302_back_to_the_build_page_is_success_not_failure(monkeypatch):
    """What real Jenkins actually answers a successful /stop with. Every
    other test here mocks a 200, which is why this went unnoticed until it
    was run against jenkins.insightfinder.com on 2026-09-30: the build
    aborted and stop_build raised `Redirect response '302 Found'` anyway,
    so the caller was told the stop had failed."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"crumbRequestField": "Jenkins-Crumb", "crumb": "abc"})
        return httpx.Response(302, headers={"Location": "/job/job/1/"})

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler)
    )

    await stop_build(_JENKINS, "job", 1)  # must not raise


@pytest.mark.asyncio
async def test_a_404_on_stop_still_raises(monkeypatch):
    """The other side of accepting 3xx: a build that does not exist, or a
    token without permission, must still surface as a failure."""
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"crumbRequestField": "Jenkins-Crumb", "crumb": "abc"})
        return httpx.Response(404)

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(handler)
    )

    with pytest.raises(httpx.HTTPStatusError):
        await stop_build(_JENKINS, "job", 1)


def _tree_handler(tree: dict, seen: list):
    """`tree` maps a folder full name ("" for the top level) to its items."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        path = request.url.path.removesuffix("/api/json")
        folder = "/".join(part for part in path.split("/job/")[1:] if part)
        return httpx.Response(200, json={"jobs": tree.get(folder, [])})

    return handler


_TREE = {
    "": [
        {"name": "CI_Pipelines", "fullName": "CI_Pipelines", "_class": "com.cloudbees.hudson.plugins.folder.Folder", "jobs": [{"name": "Kservectl"}]},
        {"name": "top-job", "fullName": "top-job", "_class": "hudson.model.FreeStyleProject"},
    ],
    "CI_Pipelines": [
        {"name": "Kservectl", "fullName": "CI_Pipelines/Kservectl", "_class": "com.cloudbees.hudson.plugins.folder.Folder", "jobs": []},
    ],
    "CI_Pipelines/Kservectl": [
        {"name": "For-ARI-Jenkins-Agent-Testing-Do-Nothing", "fullName": "CI_Pipelines/Kservectl/For-ARI-Jenkins-Agent-Testing-Do-Nothing", "_class": "org.jenkinsci.plugins.workflow.job.WorkflowJob"},
    ],
}


@pytest.mark.asyncio
async def test_list_all_jobs_walks_every_nested_folder(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(_tree_handler(_TREE, seen))
    )

    index = await list_all_jobs(_JENKINS)

    assert [j["full_name"] for j in index] == [
        "CI_Pipelines",
        "top-job",
        "CI_Pipelines/Kservectl",
        "CI_Pipelines/Kservectl/For-ARI-Jenkins-Agent-Testing-Do-Nothing",
    ]
    assert index[0]["container"] and not index[1]["container"]
    assert index[3]["kind"] == "WorkflowJob"
    assert "https://jenkins.test/job/CI_Pipelines/job/Kservectl/api/json?tree=" in "\n".join(seen)
    assert all("jobs%5Bname%2CfullName" in url or "jobs[name,fullName" in url for url in seen)


@pytest.mark.asyncio
async def test_list_all_jobs_stops_at_the_cap(monkeypatch):
    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _mock_async_client_factory(_tree_handler(_TREE, []))
    )

    index = await list_all_jobs(_JENKINS, max_jobs=2)

    assert [j["full_name"] for j in index] == ["CI_Pipelines", "top-job"]


@pytest.mark.asyncio
async def test_list_all_jobs_raises_when_jenkins_refuses(monkeypatch):
    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient",
        _mock_async_client_factory(lambda request: httpx.Response(403)),
    )

    with pytest.raises(httpx.HTTPStatusError):
        await list_all_jobs(_JENKINS)


def test_jobs_named_in_ignores_case_and_separators_and_prefers_longer_names():
    index = [
        {"full_name": "a/deploy", "name": "deploy", "kind": "WorkflowJob", "container": False},
        {"full_name": "b/deploy-prod", "name": "deploy-prod", "kind": "WorkflowJob", "container": False},
        {"full_name": "c/ci", "name": "ci", "kind": "WorkflowJob", "container": False},
        {"full_name": "d/other", "name": "other-job", "kind": "WorkflowJob", "container": False},
    ]

    hits = jobs_named_in(index, "Why did Deploy_Prod fail in CI?")

    assert [j["full_name"] for j in hits] == ["b/deploy-prod", "a/deploy"]


def test_jobs_named_in_does_not_match_a_name_inside_a_longer_word():
    index = [
        {"full_name": "a/test", "name": "test", "kind": "Folder", "container": True},
        {
            "full_name": "CI_Pipelines/Kservectl/For-ARI-Jenkins-Agent-Testing-Do-Nothing",
            "name": "For-ARI-Jenkins-Agent-Testing-Do-Nothing",
            "kind": "WorkflowJob",
            "container": False,
        },
    ]

    hits = jobs_named_in(index, "Find the Jenkins job For-ARI-Jenkins-Agent-Testing-Do-Nothing. Which folder?")

    assert [j["full_name"] for j in hits] == ["CI_Pipelines/Kservectl/For-ARI-Jenkins-Agent-Testing-Do-Nothing"]
