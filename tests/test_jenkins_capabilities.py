import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common.capabilities_base import StepContext  # noqa: E402
from jenkins_agent.capabilities import (  # noqa: E402
    diagnose,
    execute_action,
    inspect,
    propose_action,
    resolve_target,
)
from jenkins_agent.tools import jenkins_rest, opencode_cli  # noqa: E402

_STUB_TRACE = {"elapsed_s": 0.0, "tool_call_counts": {}, "tool_call_total": 0, "slowest_gaps": []}

_JENKINS_CONFIG = {
    "base_url": "https://jenkins.example.com",
    "auth": {"type": "api_token", "user": "bot", "token": "tok"},
}


def _ctx(
    capability: str, results: dict, tools: dict, params: dict | None = None, confirmed: bool = False
) -> StepContext:
    return StepContext(
        request_id="req-1",
        workspace="/tmp/ws",
        prompt="how's the checkout deploy doing?",
        config={
            "jenkins": _JENKINS_CONFIG,
            "llm": {"provider": "anthropic", "api_key": "sk-x", "model": "claude-sonnet-5"},
        },
        capability=capability,
        params=params or {},
        results=results,
        tools=tools,
        confirmed=confirmed,
    )


@pytest.mark.asyncio
async def test_execute_action_refuses_without_a_confirmed_action_in_params():
    ctx = _ctx("execute_action", results={}, tools={}, params={})

    with pytest.raises(RuntimeError, match="no confirmed pending_action"):
        await execute_action.run(ctx)


@pytest.mark.asyncio
async def test_execute_action_refuses_a_stale_confirmed_action():
    ctx = _ctx(
        "execute_action",
        results={},
        tools={},
        params={
            "action": "trigger_build",
            "job": "deploy/checkout-service",
            "created_at": "2020-01-01T00:00:00+00:00",
        },
    )

    with pytest.raises(RuntimeError, match="too stale"):
        await execute_action.run(ctx)


_TRIGGER = {"action": "trigger_build", "job": "deploy/checkout-service", "parameters": {"ENV": "staging"}}


def _trigger_ctx(trigger, matching=None, opencode=None):
    tools = {"jenkins_trigger_build": trigger, "jenkins_matching_builds": matching or AsyncMock(return_value=[])}
    if opencode is not None:
        tools["opencode"] = opencode
    return _ctx("execute_action", results={}, confirmed=True, params=dict(_TRIGGER), tools=tools)


@pytest.fixture
def _no_landing_wait(monkeypatch):
    monkeypatch.setattr(execute_action, "LANDING_WAIT_SECONDS", 0)


@pytest.mark.asyncio
async def test_execute_action_triggers_over_rest_with_exactly_the_confirmed_parameters():
    """2026-12-04: the opencode run that used to send the trigger stalled for
    minutes before calling triggerBuild; once a proposal is approved there is
    nothing left for a model to decide."""
    trigger = AsyncMock(return_value={"queue_id": 501, "build_number": 28, "queue_url": "http://j/queue/item/501/"})
    opencode = AsyncMock()

    result = (await execute_action.run(_trigger_ctx(trigger, opencode=opencode)))["result"]

    trigger.assert_awaited_once_with(_JENKINS_CONFIG, "deploy/checkout-service", {"ENV": "staging"})
    opencode.assert_not_awaited()
    assert result["triggered"] is True
    assert result["build_number"] == 28
    assert "Build #28 was started" in result["outcome"]


@pytest.mark.asyncio
async def test_a_trigger_still_in_the_queue_says_so():
    trigger = AsyncMock(return_value={"queue_id": 501, "build_number": None, "queue_url": "http://j/queue/item/501/"})

    result = (await execute_action.run(_trigger_ctx(trigger)))["result"]

    assert result["triggered"] is True
    assert "queue item 501" in result["outcome"] and "had not started yet" in result["outcome"]


@pytest.mark.asyncio
async def test_a_trigger_jenkins_rejects_before_sending_starts_nothing():
    trigger = AsyncMock(side_effect=ValueError("Jenkins job 'deploy/checkout-service' has no parameter(s) ENV"))

    result = (await execute_action.run(_trigger_ctx(trigger)))["result"]

    assert result["triggered"] is False
    assert "No build was started" in result["outcome"] and "has no parameter(s) ENV" in result["outcome"]


@pytest.mark.asyncio
async def test_a_trigger_whose_response_was_lost_is_checked_and_not_resent(_no_landing_wait):
    trigger = AsyncMock(side_effect=RuntimeError("Jenkins API trigger failed after 1 attempt(s): ReadTimeout"))
    matching = AsyncMock(side_effect=[[], [{"where": "queued", "queue_id": 77, "parameters": {"ENV": "staging"}}]])

    result = (await execute_action.run(_trigger_ctx(trigger, matching)))["result"]

    assert trigger.await_count == 1
    assert result["triggered"] is True
    assert "queue item 77 (queued)" in result["outcome"]


@pytest.mark.asyncio
async def test_a_failed_trigger_that_did_not_land_reports_nothing_started(_no_landing_wait):
    trigger = AsyncMock(side_effect=RuntimeError("Jenkins API trigger failed after 1 attempt(s): ConnectError"))

    result = (await execute_action.run(_trigger_ctx(trigger)))["result"]

    assert trigger.await_count == 1
    assert result["triggered"] is False
    assert "No build was started" in result["outcome"]


@pytest.mark.asyncio
async def test_a_failed_trigger_that_cannot_be_checked_is_reported_as_unknown(_no_landing_wait):
    trigger = AsyncMock(side_effect=RuntimeError("Jenkins API trigger failed after 1 attempt(s): ReadTimeout"))
    matching = AsyncMock(side_effect=[[], httpx.ConnectError("down")])

    with pytest.raises(RuntimeError, match="unknown"):
        await execute_action.run(_trigger_ctx(trigger, matching))
    assert trigger.await_count == 1


@pytest.mark.asyncio
async def test_a_trigger_is_not_sent_while_an_identical_build_runs():
    """2026-12-04: whether execute_action noticed a running build with the
    same parameters depended on the model; once it did and reported a
    trigger anyway, once it started duplicate build #14."""
    trigger = AsyncMock()
    matching = AsyncMock(return_value=[{"where": "running", "number": 13, "parameters": {"ENV": "staging"}}])

    result = (await execute_action.run(_trigger_ctx(trigger, matching)))["result"]

    matching.assert_awaited_once_with(_JENKINS_CONFIG, "deploy/checkout-service", {"ENV": "staging"})
    trigger.assert_not_awaited()
    assert result["triggered"] is False
    assert "build #13 (running)" in result["outcome"]


@pytest.mark.asyncio
async def test_a_trigger_still_goes_ahead_when_the_duplicate_check_fails():
    trigger = AsyncMock(return_value={"queue_id": 1, "build_number": 2, "queue_url": ""})

    result = (await execute_action.run(_trigger_ctx(trigger, AsyncMock(side_effect=httpx.ConnectError("down")))))["result"]

    assert result["triggered"] is True


def test_the_new_rest_tools_are_declared():
    import yaml

    root = Path(__file__).resolve().parents[1] / "configs" / "jenkins"
    caps = yaml.safe_load((root / "capabilities.yaml").read_text())["capabilities"]
    tools = yaml.safe_load((root / "tools.yaml").read_text())["tools"]
    assert "jenkins_current_activity" in caps["inspect"]["tools"]
    assert "jenkins_matching_builds" in caps["execute_action"]["tools"]
    assert tools["jenkins_current_activity"]["function"] == "current_activity"
    assert tools["jenkins_matching_builds"]["function"] == "matching_builds"


@pytest.mark.asyncio
async def test_execute_action_refuses_trigger_build_without_the_structural_confirmed_flag():
    # The hard gate: even fully well-formed params (as if the planner had
    # somehow reconstructed them from a conversational "yes") must not be
    # enough on their own -- ctx.confirmed is what execute_action actually
    # checks, and the planner's own JSON output has no way to set it.
    trigger = AsyncMock()
    ctx = _ctx(
        "execute_action",
        results={},
        tools={"jenkins_trigger_build": trigger, "jenkins_matching_builds": AsyncMock(return_value=[])},
        params={"action": "trigger_build", "job": "deploy/checkout-service", "parameters": {"ENV": "staging"}},
        confirmed=False,
    )

    with pytest.raises(RuntimeError, match="requires the structured confirm_pending_action"):
        await execute_action.run(ctx)
    trigger.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_action_refuses_stop_build_without_the_structural_confirmed_flag():
    # Same hard gate as trigger_build since 2026-09-30: well-formed params
    # alone are not enough, because the planner can produce those from a
    # conversational "yes" but cannot set ctx.confirmed.
    stop_build = AsyncMock()
    ctx = _ctx(
        "execute_action",
        results={},
        tools={"jenkins_stop_build": stop_build},
        params={"action": "stop_build", "job": "deploy/checkout-service", "build_number": 42},
        confirmed=False,
    )

    with pytest.raises(RuntimeError, match="requires the structured confirm_pending_action"):
        await execute_action.run(ctx)
    stop_build.assert_not_awaited()


def _running():
    return AsyncMock(return_value={"building": True, "result": None})


@pytest.mark.asyncio
async def test_execute_action_stops_a_build_once_structurally_confirmed():
    stop_build = AsyncMock()
    ctx = _ctx(
        "execute_action",
        results={},
        tools={"jenkins_stop_build": stop_build, "jenkins_build_state": _running()},
        params={"action": "stop_build", "job": "deploy/checkout-service", "build_number": 42},
        confirmed=True,
    )

    result = await execute_action.run(ctx)

    stop_build.assert_awaited_once_with(_JENKINS_CONFIG, "deploy/checkout-service", 42)
    assert result["result"]["action"] == "stop_build"


@pytest.mark.asyncio
async def test_a_build_number_that_came_back_as_a_float_still_builds_an_integer_url():
    """The shape a confirmed stop_build actually arrives in. A2A artifacts
    round-trip through protobuf `Value`, whose only numeric type is a
    double, so `10` is published and `10.0` comes back -- and `/job/X/10.0/stop`
    is a 404. Live failure 2026-10-08; everything else about the path was
    already correct, which is what made it hard to see."""
    stop_build = AsyncMock()
    ctx = _ctx(
        "execute_action",
        results={},
        tools={"jenkins_stop_build": stop_build, "jenkins_build_state": _running()},
        params={"action": "stop_build", "job": "deploy/checkout-service", "build_number": 42.0},
        confirmed=True,
    )

    await execute_action.run(ctx)

    passed = stop_build.await_args.args[2]
    assert passed == 42 and isinstance(passed, int), f"got {passed!r} ({type(passed).__name__})"


@pytest.mark.asyncio
async def test_a_build_number_that_is_not_a_whole_number_is_refused():
    """Coercion must not quietly round. A fractional build number means
    something upstream is wrong, and silently stopping build 42 because the
    request said 42.5 would be worse than failing."""
    stop_build = AsyncMock()
    ctx = _ctx(
        "execute_action",
        results={},
        tools={"jenkins_stop_build": stop_build},
        params={"action": "stop_build", "job": "deploy/checkout-service", "build_number": 42.5},
        confirmed=True,
    )

    with pytest.raises(RuntimeError, match="not a whole number"):
        await execute_action.run(ctx)
    stop_build.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_mutating_action_can_run_on_params_alone():
    """The property the gate exists for, stated once over every action the
    agent can propose: concrete params are never sufficient -- only the
    structured confirm resume sets ctx.confirmed."""
    for params in (
        {"action": "trigger_build", "job": "deploy/checkout-service", "parameters": {"ENV": "staging"}},
        {"action": "stop_build", "job": "deploy/checkout-service", "build_number": 42},
    ):
        tools = {"jenkins_trigger_build": AsyncMock(), "jenkins_stop_build": AsyncMock(),
                 "jenkins_matching_builds": AsyncMock(return_value=[]), "jenkins_build_state": AsyncMock()}
        ctx = _ctx("execute_action", results={}, tools=tools, params=params, confirmed=False)
        with pytest.raises(RuntimeError, match="requires the structured confirm_pending_action"):
            await execute_action.run(ctx)
        for tool in tools.values():
            if isinstance(tool, AsyncMock):
                tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_action_stops_via_direct_rest_not_opencode():
    stop_build = AsyncMock()
    opencode = AsyncMock()
    ctx = _ctx(
        "execute_action",
        results={},
        tools={"jenkins_stop_build": stop_build, "jenkins_build_state": _running(), "opencode": opencode},
        params={"action": "stop_build", "job": "deploy/checkout-service", "build_number": 42},
        confirmed=True,
    )

    result = await execute_action.run(ctx)

    stop_build.assert_awaited_once_with(_JENKINS_CONFIG, "deploy/checkout-service", 42)
    opencode.assert_not_awaited()
    assert result["result"]["stopped"] is True
    assert result["result"]["build_number"] == 42


@pytest.mark.asyncio
async def test_a_confirmed_stop_of_a_build_that_already_ended_says_so_and_sends_nothing():
    """On 2026-12-03 build #9 was already ABORTED when the stop was approved,
    and the reply still said it "has been stopped", so the approval looked
    like what stopped it."""
    stop_build = AsyncMock()
    ctx = _ctx(
        "execute_action",
        results={},
        tools={
            "jenkins_stop_build": stop_build,
            "jenkins_build_state": AsyncMock(return_value={"building": False, "result": "ABORTED"}),
        },
        params={"action": "stop_build", "job": "deploy/checkout-service", "build_number": 9},
        confirmed=True,
    )

    result = await execute_action.run(ctx)

    stop_build.assert_not_awaited()
    assert result["result"]["stopped"] is False
    assert "no longer running" in result["result"]["outcome"]
    assert "ABORTED" in result["result"]["outcome"]


def test_execute_action_declares_the_build_state_tool():
    import yaml

    caps = yaml.safe_load((Path(__file__).resolve().parents[1] / "configs/jenkins/capabilities.yaml").read_text())
    assert "jenkins_build_state" in caps["capabilities"]["execute_action"]["tools"]


def test_only_ari_jenkins_act_can_call_a_mutating_jenkins_tool():
    read = opencode_cli._AGENT_DEFS["ari-jenkins-read"]["tools"]
    act = opencode_cli._AGENT_DEFS["ari-jenkins-act"]["tools"]

    # execute_action triggers builds; nothing proposes the other three, and
    # replayBuild would be arbitrary Groovy on the controller.
    assert act["jenkins_triggerBuild"] is True
    assert read["jenkins_triggerBuild"] is False
    for name in ("updateBuild", "rebuildBuild", "replayBuild", "cancelBuild", "createPipeline"):
        assert read[f"jenkins_{name}"] is False
        assert act[f"jenkins_{name}"] is False

    for name, definition in opencode_cli._AGENT_DEFS.items():
        assert definition["mode"] == "primary", f"{name} must be mode=primary or --agent silently ignores it"
        assert definition["tools"]["task"] is False
        assert definition["permission"]["edit"] == "deny"
        assert definition["permission"]["bash"] == "deny"


def test_read_agent_leaves_every_read_only_jenkins_tool_reachable(tmp_path):
    """The 2026-09-28 regression: a `jenkins_*: False` wildcard denied the
    plugin's 15 read-only tools along with its 4 mutating ones, so
    resolve_target/inspect/diagnose/propose_action reached Jenkins with no
    tools at all and the model reported no MCP server was connected."""
    path = opencode_cli.write_config(
        str(tmp_path), {"provider": "anthropic", "api_key": "k", "model": "m"}, _JENKINS_CONFIG
    )
    cfg = json.loads(Path(path).read_text())

    blocks = [cfg["tools"]] + [a["tools"] for a in cfg["agent"].values()]
    for block in blocks:
        for tool in ("jenkins_getJob", "jenkins_getBuild", "jenkins_getBuildLog", "jenkins_whoAmI"):
            assert block.get(tool, True) is not False, f"{tool} must stay reachable"


def test_write_config_points_opencode_at_a_base_url(tmp_path):
    llm = {"provider": "moonshotai", "api_key": "k", "model": "kimi-linear-48b", "base_url": "https://pod/v1"}
    path = opencode_cli.write_config(str(tmp_path), llm, _JENKINS_CONFIG)
    provider = json.loads(Path(path).read_text())["provider"]["moonshotai"]
    assert provider["options"] == {"apiKey": "k", "baseURL": "https://pod/v1"}
    assert provider["models"] == {"kimi-linear-48b": {"name": "kimi-linear-48b", "tool_call": True}}


def test_no_tools_permission_anywhere_uses_a_wildcard(tmp_path):
    """opencode runs with --auto, so a permission entry is only as good as
    its match. A wildcard fails open in one direction (stops matching, denies
    nothing) and shut in the other (matches too much, denies the reads) — the
    second is what actually happened. Exact names only, everywhere."""
    path = opencode_cli.write_config(
        str(tmp_path), {"provider": "anthropic", "api_key": "k", "model": "m"}, _JENKINS_CONFIG
    )
    cfg = json.loads(Path(path).read_text())

    for where, block in [("global", cfg["tools"])] + [(n, a["tools"]) for n, a in cfg["agent"].items()]:
        for tool in block:
            assert "*" not in tool, f"{where}: wildcard permission {tool!r}"


def test_mutating_tool_names_match_the_plugins_destructive_set():
    """Pinned from a live `tools/list` on test Jenkins, 2026-12-03: 23 tools,
    6 without readOnlyHint. cancelBuild and createPipeline arrived with a
    plugin upgrade after the 2026-09-18 list of 4; run_opencode also denies
    whatever the live list adds beyond these."""
    assert set(opencode_cli._MUTATING_TOOLS) == {
        "triggerBuild",
        "updateBuild",
        "rebuildBuild",
        "replayBuild",
        "cancelBuild",
        "createPipeline",
    }


_LIVE_TOOLS = [
    {"name": "getJob", "annotations": {"readOnlyHint": True, "destructiveHint": False}},
    {"name": "getBuild", "annotations": {"readOnlyHint": True}},
    {"name": "triggerBuild", "annotations": {"readOnlyHint": False, "destructiveHint": True}},
    {"name": "cancelBuild", "annotations": {"readOnlyHint": False, "destructiveHint": True}},
    {"name": "deleteJob", "annotations": {"destructiveHint": True}},
    {"name": "unannotatedTool"},
]


def _write(tmp_path):
    return Path(
        opencode_cli.write_config(
            str(tmp_path), {"provider": "anthropic", "api_key": "k", "model": "m"}, _JENKINS_CONFIG
        )
    )


def test_every_tool_not_marked_read_only_is_denied_by_exact_name(tmp_path):
    path = _write(tmp_path)

    denied = opencode_cli.deny_tools_not_marked_read_only(path, _LIVE_TOOLS)

    cfg = json.loads(path.read_text())
    read = cfg["agent"]["ari-jenkins-read"]["tools"]
    act = cfg["agent"]["ari-jenkins-act"]["tools"]
    assert denied == ["jenkins_cancelBuild", "jenkins_deleteJob", "jenkins_triggerBuild", "jenkins_unannotatedTool"]
    for block in (cfg["tools"], read, act):
        assert block["jenkins_deleteJob"] is False
        assert block["jenkins_unannotatedTool"] is False
        assert block["jenkins_cancelBuild"] is False
        assert "jenkins_getJob" not in block
    assert read["jenkins_triggerBuild"] is False
    assert act["jenkins_triggerBuild"] is True


def _opencode_ctx(tmp_path, capability):
    ctx = _ctx(capability, results={}, tools={})
    ctx.workspace = str(tmp_path)
    return ctx


@pytest.mark.asyncio
async def test_a_tool_the_live_plugin_adds_is_denied_before_opencode_starts(tmp_path, monkeypatch):
    _write(tmp_path)
    seen = {}

    async def fake_run(ctx, instruction, agent, **kwargs):
        seen["cfg"] = json.loads((tmp_path / "opencode.json").read_text())
        return {"text": "ok", "trace": {"tool_call_counts": {"jenkins_getJob": 1}}}

    monkeypatch.setattr(opencode_cli.jenkins_rest, "list_mcp_tools", AsyncMock(return_value=_LIVE_TOOLS))
    monkeypatch.setattr(opencode_cli, "_run_opencode", fake_run)

    await opencode_cli.run_opencode(_opencode_ctx(tmp_path, "resolve_target"), "find it")

    assert seen["cfg"]["agent"]["ari-jenkins-read"]["tools"]["jenkins_deleteJob"] is False


@pytest.mark.asyncio
async def test_a_read_step_that_called_cancel_build_fails(tmp_path, monkeypatch):
    """The 2026-12-03 incident: resolve_target called jenkins_cancelBuild on
    builds #7, #8 and #9 before any proposal was shown."""
    _write(tmp_path)

    async def fake_run(ctx, instruction, agent, **kwargs):
        return {"text": "stopped it", "trace": {"tool_call_counts": {"jenkins_getJob": 1, "jenkins_cancelBuild": 1}}}

    monkeypatch.setattr(opencode_cli.jenkins_rest, "list_mcp_tools", AsyncMock(return_value=_LIVE_TOOLS))
    monkeypatch.setattr(opencode_cli, "_run_opencode", fake_run)

    with pytest.raises(RuntimeError, match="jenkins_cancelBuild"):
        await opencode_cli.run_opencode(_opencode_ctx(tmp_path, "resolve_target"), "stop the build")


@pytest.mark.asyncio
async def test_execute_action_may_still_trigger_a_build(tmp_path, monkeypatch):
    _write(tmp_path)

    async def fake_run(ctx, instruction, agent, **kwargs):
        return {"text": "triggered", "trace": {"tool_call_counts": {"jenkins_triggerBuild": 1}}}

    monkeypatch.setattr(opencode_cli.jenkins_rest, "list_mcp_tools", AsyncMock(return_value=_LIVE_TOOLS))
    monkeypatch.setattr(opencode_cli, "_run_opencode", fake_run)

    result = await opencode_cli.run_opencode(_opencode_ctx(tmp_path, "execute_action"), "trigger")

    assert result["text"] == "triggered"


@pytest.mark.asyncio
async def test_a_stalled_read_step_is_rerun_once_in_a_fresh_session(tmp_path, monkeypatch):
    """2026-12-04: read steps intermittently went silent for 210-285 s."""
    _write(tmp_path)
    calls = []

    async def fake_run(ctx, instruction, agent, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise opencode_cli.OpencodeStalled("printed nothing for 90s")
        return {"text": "found", "trace": {"tool_call_counts": {"jenkins_getJob": 1}}}

    monkeypatch.setattr(opencode_cli.jenkins_rest, "list_mcp_tools", AsyncMock(return_value=_LIVE_TOOLS))
    monkeypatch.setattr(opencode_cli, "_run_opencode", fake_run)

    result = await opencode_cli.run_opencode(_opencode_ctx(tmp_path, "propose_action"), "propose", continue_session=True)

    assert result["text"] == "found"
    assert [c["continue_session"] for c in calls] == [True, False]
    assert all(c["idle_seconds"] == opencode_cli.READ_IDLE_SECONDS for c in calls)


@pytest.mark.asyncio
async def test_a_read_step_that_stalls_twice_fails(tmp_path, monkeypatch):
    _write(tmp_path)

    async def fake_run(ctx, instruction, agent, **kwargs):
        raise opencode_cli.OpencodeStalled("printed nothing for 90s")

    monkeypatch.setattr(opencode_cli.jenkins_rest, "list_mcp_tools", AsyncMock(return_value=_LIVE_TOOLS))
    monkeypatch.setattr(opencode_cli, "_run_opencode", fake_run)

    with pytest.raises(opencode_cli.OpencodeStalled):
        await opencode_cli.run_opencode(_opencode_ctx(tmp_path, "resolve_target"), "find it")


@pytest.mark.asyncio
async def test_execute_action_gets_the_idle_limit_but_no_rerun_in_the_wrapper(tmp_path, monkeypatch):
    _write(tmp_path)
    calls = []

    async def fake_run(ctx, instruction, agent, **kwargs):
        calls.append(kwargs)
        raise opencode_cli.OpencodeStalled("printed nothing for 90s")

    monkeypatch.setattr(opencode_cli.jenkins_rest, "list_mcp_tools", AsyncMock(return_value=_LIVE_TOOLS))
    monkeypatch.setattr(opencode_cli, "_run_opencode", fake_run)

    with pytest.raises(opencode_cli.OpencodeStalled):
        await opencode_cli.run_opencode(_opencode_ctx(tmp_path, "execute_action"), "trigger")
    assert len(calls) == 1
    assert calls[0]["idle_seconds"] == opencode_cli.READ_IDLE_SECONDS


@pytest.mark.asyncio
async def test_when_the_live_tool_list_fails_the_static_denies_still_hold(tmp_path, monkeypatch):
    _write(tmp_path)

    async def fake_run(ctx, instruction, agent, **kwargs):
        return {"text": "", "trace": {"tool_call_counts": {"jenkins_createPipeline": 1}}}

    monkeypatch.setattr(
        opencode_cli.jenkins_rest, "list_mcp_tools", AsyncMock(side_effect=httpx.ConnectError("down"))
    )
    monkeypatch.setattr(opencode_cli, "_run_opencode", fake_run)

    with pytest.raises(RuntimeError, match="jenkins_createPipeline"):
        await opencode_cli.run_opencode(_opencode_ctx(tmp_path, "inspect"), "look")


def test_permission_prefix_follows_the_mcp_server_key(tmp_path):
    """opencode derives a remote MCP tool's name from the server's config
    key, so renaming the server without renaming the permissions would
    detach one from the other and silently un-deny every mutation."""
    path = opencode_cli.write_config(
        str(tmp_path), {"provider": "anthropic", "api_key": "k", "model": "m"}, _JENKINS_CONFIG
    )
    cfg = json.loads(Path(path).read_text())

    assert list(cfg["mcp"]) == [opencode_cli._MCP_SERVER_NAME]
    for name in opencode_cli._MUTATING_TOOLS:
        assert f"{opencode_cli._MCP_SERVER_NAME}_{name}" in cfg["tools"]


def test_jenkins_rest_job_url_handles_nested_folders():
    url = jenkins_rest.job_url("https://jenkins.example.com", "team/deploy/checkout-service")
    assert url == "https://jenkins.example.com/job/team/job/deploy/job/checkout-service"


def test_jenkins_rest_auth_header_basic_for_api_token():
    header = jenkins_rest._auth_header({"type": "api_token", "user": "bot", "token": "tok"})
    assert header.startswith("Basic ")


def test_jenkins_rest_auth_header_bearer():
    header = jenkins_rest._auth_header({"type": "bearer", "token": "tok"})
    assert header == "Bearer tok"


_INDEX = [
    {"full_name": "CI_Pipelines", "name": "CI_Pipelines", "kind": "Folder", "container": True},
    {"full_name": "CI_Pipelines/Kservectl", "name": "Kservectl", "kind": "Folder", "container": True},
    {
        "full_name": "CI_Pipelines/Kservectl/For-ARI-Jenkins-Agent-Testing-Do-Nothing",
        "name": "For-ARI-Jenkins-Agent-Testing-Do-Nothing",
        "kind": "WorkflowJob",
        "container": False,
    },
]


@pytest.mark.asyncio
async def test_list_all_jobs_records_the_latest_completed_build(monkeypatch):
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        assert "lastCompletedBuild[number,result,timestamp]" in request.url.params["tree"]
        return httpx.Response(200, json={"jobs": [
            {"name": "a", "fullName": "a", "_class": "x.WorkflowJob",
             "lastCompletedBuild": {"number": 3, "result": "FAILURE", "timestamp": 5}},
            {"name": "b", "fullName": "b", "_class": "x.WorkflowJob", "lastCompletedBuild": None},
        ]})

    monkeypatch.setattr(
        "jenkins_agent.tools.jenkins_rest.httpx.AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )

    jobs = await jenkins_rest.list_all_jobs(_JENKINS_CONFIG)

    assert (jobs[0]["last_number"], jobs[0]["last_result"], jobs[0]["last_time"]) == (3, "FAILURE", 5)
    assert jobs[1]["last_result"] is None


def test_the_planner_is_told_to_look_up_jenkins_and_to_refuse_other_changes():
    """2026-12-03/04: "Which Jenkins jobs failed recently?" got a respond-only
    plan that said the agent had no Jenkins access, and "Delete the job ..."
    got a respond-only plan that offered to delete it after a confirmation."""
    from jenkins_agent.meta import META

    guidance = META.planner_domain_guidance
    assert "which jobs failed recently?" in guidance
    assert "never answer that it has no access to Jenkins" in guidance
    assert "triggering a build and stopping" in guidance
    assert "does not offer to do it after a confirmation" in guidance
    assert "refuse any other change" in META.respond_domain_note


