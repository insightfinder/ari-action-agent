import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jenkins_agent.tools.jenkins_rest import job_url, jobs_named_in, list_all_jobs, stop_build  # noqa: E402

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
