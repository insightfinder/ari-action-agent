"""The Jenkins read steps after opencode was taken out of them (2026-12-04):
REST facts read in code plus one model call with no tools."""

import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common.capabilities_base import StepContext  # noqa: E402
from jenkins_agent import facts  # noqa: E402
from jenkins_agent.capabilities import diagnose, inspect, propose_action, resolve_target  # noqa: E402
from jenkins_agent.tools import jenkins_rest  # noqa: E402

_JENKINS = {"base_url": "https://jenkins.example.com", "auth": {"type": "api_token", "user": "bot", "token": "tok"}}
_JOB = "CI_Pipelines/Kservectl/For-ARI-Jenkins-Agent-Testing-Do-Nothing"

_INDEX = [
    {"full_name": "CI_Pipelines", "name": "CI_Pipelines", "kind": "Folder", "container": True},
    {"full_name": "CI_Pipelines/Kservectl", "name": "Kservectl", "kind": "Folder", "container": True},
    {"full_name": _JOB, "name": "For-ARI-Jenkins-Agent-Testing-Do-Nothing", "kind": "WorkflowJob", "container": False,
     "last_number": 31, "last_result": "SUCCESS", "last_time": 1796370000000},
    {"full_name": "CI_Pipelines/KafkaService/dev/1-build", "name": "1-build", "kind": "WorkflowJob", "container": False,
     "last_number": 70, "last_result": "FAILURE", "last_time": 1796300000000},
    {"full_name": "Jenkins-Backup", "name": "Jenkins-Backup", "kind": "FreeStyleProject", "container": False,
     "last_number": None, "last_result": None, "last_time": None},
]

_DETAIL = {
    "job": _JOB,
    "description": "Echo and sleep, for agent tests",
    "buildable": True,
    "in_queue": False,
    "health": ["Build stability: No recent builds failed."],
    "parameters": [
        {"name": "SLEEP_SECONDS", "type": "String", "default": "30", "choices": None, "description": None},
        {"name": "MESSAGE", "type": "String", "default": "hello", "choices": None, "description": None},
        {"name": "SHOULD_FAIL", "type": "Boolean", "default": False, "choices": None, "description": None},
        {"name": "MODE", "type": "Choice", "default": "fast", "choices": ["fast", "slow"], "description": None},
    ],
    "builds": [
        {"number": 31, "building": True, "result": None, "timestamp": 1796370000000, "duration": 0, "parameters": {"SLEEP_SECONDS": "600"}},
        {"number": 30, "building": False, "result": "ABORTED", "timestamp": 1796360000000, "duration": 60000, "parameters": {}},
    ],
}


def _ctx(capability, *, prompt, results=None, tools=None):
    return StepContext(
        request_id="req-1",
        workspace="/tmp/ws",
        prompt=prompt,
        config={"jenkins": _JENKINS, "llm": {"provider": "anthropic", "api_key": "k", "model": "m"}},
        capability=capability,
        params={},
        results=results or {},
        tools=tools or {},
        confirmed=False,
    )


def _resolve_tools(llm_reply="{}"):
    return {
        "jenkins_list_jobs": AsyncMock(return_value=_INDEX),
        "jenkins_jobs_named_in": jenkins_rest.jobs_named_in,
        "jenkins_job_detail": AsyncMock(return_value=_DETAIL),
        "llm_complete": AsyncMock(return_value=llm_reply),
    }


@pytest.mark.asyncio
async def test_a_named_job_is_resolved_without_asking_the_model():
    tools = _resolve_tools()
    result = await resolve_target.run(_ctx("resolve_target", prompt="Stop build #31 of For-ARI-Jenkins-Agent-Testing-Do-Nothing.", tools=tools))

    tools["llm_complete"].assert_not_awaited()
    tools["jenkins_job_detail"].assert_awaited_once_with(_JENKINS, _JOB)
    assert result["job"] == _JOB and result["build_number"] == 31
    assert "#31 RUNNING" in result["resolution"] and "SLEEP_SECONDS" in result["resolution"]


@pytest.mark.asyncio
async def test_an_unnamed_job_is_picked_by_the_model_only_from_the_list():
    tools = _resolve_tools('{"job": "CI_Pipelines/KafkaService/dev/1-build", "candidates": [], "reason": "the kafka dev build"}')
    result = await resolve_target.run(_ctx("resolve_target", prompt="why is the kafka dev build red?", tools=tools))

    assert result["job"] == "CI_Pipelines/KafkaService/dev/1-build"
    listed = tools["llm_complete"].await_args.args[2]
    assert _JOB in listed and "CI_Pipelines/Kservectl (" not in listed


@pytest.mark.asyncio
async def test_an_invented_job_name_from_the_model_is_not_used():
    tools = _resolve_tools('{"job": "CI/made-up", "candidates": ["CI/made-up", "Jenkins-Backup"], "reason": "x"}')
    result = await resolve_target.run(_ctx("resolve_target", prompt="restart the thing", tools=tools))

    assert result["job"] is None
    assert result["candidates"] == ["Jenkins-Backup"]
    tools["jenkins_job_detail"].assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_target_says_so_when_the_job_list_cannot_be_read():
    tools = _resolve_tools()
    tools["jenkins_list_jobs"] = AsyncMock(side_effect=httpx.ConnectError("down"))
    result = await resolve_target.run(_ctx("resolve_target", prompt="status of anything", tools=tools))

    assert result["job"] is None and "could not be read" in result["resolution"]


def _activity():
    return AsyncMock(return_value={
        "running": [{"job": "NBC BIC Automation/NBC Stage", "number": 18397, "node": "Built-In Node", "started": 1764529380000}],
        "queue": [],
    })


@pytest.mark.asyncio
async def test_inspect_answers_from_the_resolved_job_and_a_named_build():
    build = {"number": 19, "building": False, "result": "SUCCESS", "timestamp": 1796350000000, "duration": 600000,
             "parameters": {}, "causes": ["Started by user Hai Chao"], "log_size": 10, "log_tail": "ok", "tests": None}
    tools = {"llm_complete": AsyncMock(return_value="#19 succeeded"), "jenkins_current_activity": _activity(),
             "jenkins_build_detail": AsyncMock(return_value=build), "jenkins_list_jobs": AsyncMock()}
    resolved = {"job": _JOB, "build_number": 19, "resolution": "Resolved job: " + _JOB}

    result = await inspect.run(_ctx("inspect", prompt="status of build #19?", results={"resolve_target": resolved}, tools=tools))

    assert result["findings"] == "#19 succeeded"
    tools["jenkins_list_jobs"].assert_not_awaited()
    user = tools["llm_complete"].await_args.args[2]
    assert "#19 SUCCESS" in user and "Started by user Hai Chao" in user
    assert "NBC BIC Automation/NBC Stage #18397" in user


@pytest.mark.asyncio
async def test_inspect_without_a_job_gets_the_overview():
    tools = {"llm_complete": AsyncMock(return_value="1 failing"), "jenkins_current_activity": _activity(),
             "jenkins_list_jobs": AsyncMock(return_value=_INDEX)}

    await inspect.run(_ctx("inspect", prompt="Which Jenkins jobs failed recently?", tools=tools))

    user = tools["llm_complete"].await_args.args[2]
    assert "Jenkins has 3 jobs in 2 folders" in user
    assert "1 SUCCESS, 1 not SUCCESS, 1 with no completed build" in user
    assert "- CI_Pipelines/KafkaService/dev/1-build #70: FAILURE" in user


@pytest.mark.asyncio
async def test_diagnose_reads_the_last_failed_build_when_none_is_named():
    build = {"number": 70, "building": False, "result": "FAILURE", "timestamp": 1796300000000, "duration": 14000,
             "parameters": {}, "causes": [], "log_size": 5000, "log_tail": "ERROR: npm ci exited 1",
             "tests": {"fail": 1, "pass": 9, "skip": 0, "failed_cases": [{"case": "a.b", "error": "boom"}]}}
    detail = AsyncMock(return_value=build)
    tools = {"llm_complete": AsyncMock(return_value="npm ci failed"), "jenkins_build_detail": detail}
    resolved = {"job": "CI_Pipelines/KafkaService/dev/1-build", "build_number": None}

    result = await diagnose.run(_ctx("diagnose", prompt="why is it red?", results={"resolve_target": resolved}, tools=tools))

    assert detail.await_args.args[2] == "lastFailedBuild"
    user = tools["llm_complete"].await_args.args[2]
    assert "ERROR: npm ci exited 1" in user and "FAILED a.b: boom" in user
    assert result["cause"] == "npm ci failed" and result["build_number"] == 70


@pytest.mark.asyncio
async def test_diagnose_without_a_job_does_not_guess():
    tools = {"llm_complete": AsyncMock(), "jenkins_build_detail": AsyncMock()}
    result = await diagnose.run(_ctx("diagnose", prompt="why is it red?",
                                     results={"resolve_target": {"job": None, "resolution": "No single job."}}, tools=tools))

    assert "No single Jenkins job" in result["cause"]
    tools["llm_complete"].assert_not_awaited()


def _propose(reply, resolved=None):
    tools = {"llm_complete": AsyncMock(return_value=reply), "jenkins_job_detail": AsyncMock(return_value=_DETAIL)}
    resolved = resolved or {"job": _JOB, "build_number": None}
    return _ctx("propose_action", prompt="do it", results={"resolve_target": resolved}, tools=tools)


@pytest.mark.asyncio
async def test_a_trigger_proposal_gets_every_default_and_the_asked_values():
    ctx = _propose('{"action": "trigger_build", "parameters": {"SLEEP_SECONDS": "600"}, "reasoning": "asked"}')
    pending = (await propose_action.run(ctx))["pending_action"]

    assert pending["action"] == "trigger_build" and pending["job"] == _JOB
    assert pending["parameters"] == {"SLEEP_SECONDS": "600", "MESSAGE": "hello", "SHOULD_FAIL": False, "MODE": "fast"}


@pytest.mark.asyncio
async def test_no_trigger_is_proposed_while_an_identical_build_runs():
    """2026-12-04: a second identical trigger was proposed and approved, and
    only then reported as not started."""
    ctx = _propose('{"action": "trigger_build", "parameters": {"SLEEP_SECONDS": "600"}}')
    matching = AsyncMock(return_value=[{"where": "running", "number": 36, "parameters": {}}])
    ctx.tools["jenkins_matching_builds"] = matching

    result = await propose_action.run(ctx)

    assert result["pending_action"] is None and result["requires_approval"] is False
    assert "build #36 is running" in result["outcome"] and "SLEEP_SECONDS=600" in result["outcome"]
    assert matching.await_args.args[2] == {"SLEEP_SECONDS": "600", "MESSAGE": "hello", "SHOULD_FAIL": False, "MODE": "fast"}


@pytest.mark.asyncio
async def test_a_failed_duplicate_check_still_proposes():
    ctx = _propose('{"action": "trigger_build", "parameters": {}}')
    ctx.tools["jenkins_matching_builds"] = AsyncMock(side_effect=httpx.ConnectError("down"))

    assert (await propose_action.run(ctx))["pending_action"]["action"] == "trigger_build"


@pytest.mark.asyncio
async def test_a_trigger_proposal_with_an_unknown_parameter_is_refused():
    ctx = _propose('{"action": "trigger_build", "parameters": {"ENV": "prod"}}')
    with pytest.raises(RuntimeError, match="no parameter.*ENV"):
        await propose_action.run(ctx)


@pytest.mark.asyncio
async def test_a_trigger_proposal_with_a_value_outside_the_choices_is_refused():
    ctx = _propose('{"action": "trigger_build", "parameters": {"MODE": "turbo"}}')
    with pytest.raises(RuntimeError, match="not a choice of MODE"):
        await propose_action.run(ctx)


@pytest.mark.asyncio
async def test_a_stop_proposal_takes_the_only_running_build():
    ctx = _propose('{"action": "stop_build", "build_number": null}')
    pending = (await propose_action.run(ctx))["pending_action"]

    assert pending["action"] == "stop_build" and pending["build_number"] == 31


@pytest.mark.asyncio
async def test_a_stop_proposal_without_a_clear_build_is_refused():
    detail = {**_DETAIL, "builds": [{**_DETAIL["builds"][0]}, {**_DETAIL["builds"][0], "number": 32}]}
    ctx = _propose('{"action": "stop_build", "build_number": null}')
    ctx.tools["jenkins_job_detail"] = AsyncMock(return_value=detail)
    with pytest.raises(RuntimeError, match="unclear.*#31, #32"):
        await propose_action.run(ctx)


@pytest.mark.asyncio
async def test_an_unsupported_action_is_refused():
    ctx = _propose('{"action": "delete_job"}')
    with pytest.raises(RuntimeError, match="only trigger and stop"):
        await propose_action.run(ctx)


@pytest.mark.asyncio
async def test_nothing_is_proposed_without_a_resolved_job():
    ctx = _propose("{}", resolved={"job": None, "resolution": "Likely candidates: a, b."})
    with pytest.raises(RuntimeError, match="no single Jenkins job.*Likely candidates"):
        await propose_action.run(ctx)
    ctx.tools["llm_complete"].assert_not_awaited()


def test_build_numbers_are_read_from_the_request():
    assert facts.build_number_in("Stop build #31 of X") == 31
    assert facts.build_number_in("what is the status of build 19?") == 19
    assert facts.build_number_in("run job-2 with SLEEP_SECONDS=600") is None


def test_no_read_step_uses_opencode():
    root = Path(__file__).resolve().parents[1] / "configs" / "jenkins"
    caps = yaml.safe_load((root / "capabilities.yaml").read_text())["capabilities"]
    tools = yaml.safe_load((root / "tools.yaml").read_text())["tools"]
    for name in ("resolve_target", "inspect", "diagnose", "propose_action", "execute_action"):
        assert "opencode" not in caps[name]["tools"], name
        for tool in caps[name]["tools"]:
            assert tool in tools, f"{name} declares unknown tool {tool}"


_REAL_CLIENT = httpx.AsyncClient


def _client(handler):
    def factory(**kwargs):
        kwargs.pop("transport", None)
        return _REAL_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    return factory


@pytest.mark.asyncio
async def test_job_detail_reads_parameters_and_builds(monkeypatch):
    def handler(request):
        return httpx.Response(200, json={
            "fullName": _JOB, "buildable": True, "inQueue": False,
            "healthReport": [{"description": "ok", "score": 100}],
            "property": [{}, {"parameterDefinitions": [
                {"name": "MODE", "type": "ChoiceParameterDefinition", "choices": ["fast", "slow"],
                 "defaultParameterValue": {"value": "fast"}}]}],
            "builds": [{"number": 3, "building": False, "result": "FAILURE", "timestamp": 1, "duration": 2,
                        "actions": [{"parameters": [{"name": "MODE", "value": "slow"}]}]}],
        })

    monkeypatch.setattr("jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _client(handler))
    detail = await jenkins_rest.job_detail(_JENKINS, _JOB)

    assert detail["parameters"] == [{"name": "MODE", "type": "Choice", "default": "fast", "choices": ["fast", "slow"], "description": None}]
    assert detail["builds"][0]["parameters"] == {"MODE": "slow"}


@pytest.mark.asyncio
async def test_build_detail_reads_only_the_tail_of_the_log(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        path = request.url.path
        if path.endswith("/api/json") and "testReport" not in path:
            return httpx.Response(200, json={"number": 70, "building": False, "result": "FAILURE", "timestamp": 1,
                                             "duration": 2, "actions": [{"causes": [{"shortDescription": "timer"}]}]})
        if path.endswith("/progressiveText"):
            start = int(request.url.params["start"])
            if start > 10**9:
                return httpx.Response(200, text="", headers={"X-Text-Size": "100000"})
            return httpx.Response(200, text="partial line\nlast 60000 bytes\nERROR: boom\n", headers={"X-Text-Size": "100000"})
        return httpx.Response(404)

    monkeypatch.setattr("jenkins_agent.tools.jenkins_rest.httpx.AsyncClient", _client(handler))
    detail = await jenkins_rest.build_detail(_JENKINS, "CI/a", "lastFailedBuild", log_tail_bytes=40000)

    starts = [int(r.url.params["start"]) for r in seen if r.url.path.endswith("/progressiveText")]
    assert starts[1] == 60000
    assert detail["log_tail"].startswith("last 60000 bytes") and "ERROR: boom" in detail["log_tail"]
    assert detail["number"] == 70 and detail["causes"] == ["timer"] and detail["tests"] is None
