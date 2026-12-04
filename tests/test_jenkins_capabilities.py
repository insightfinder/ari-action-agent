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
async def test_resolve_target_writes_config_before_calling_opencode():
    write_config = Mock()
    opencode = AsyncMock(return_value={"text": "deploy/checkout-service/main", "trace": _STUB_TRACE})
    ctx = _ctx("resolve_target", results={}, tools={"opencode_config": write_config, "opencode": opencode})

    result = await resolve_target.run(ctx)

    write_config.assert_called_once_with("/tmp/ws", ctx.config["llm"], _JENKINS_CONFIG)
    assert result["resolution"] == "deploy/checkout-service/main"


@pytest.mark.asyncio
async def test_inspect_includes_the_resolved_target_in_its_instruction():
    opencode = AsyncMock(return_value={"text": "status: SUCCESS", "trace": _STUB_TRACE})
    ctx = _ctx(
        "inspect",
        results={"resolve_target": {"resolution": "deploy/checkout-service/main"}},
        tools={"opencode_config": Mock(), "opencode": opencode},
    )

    await inspect.run(ctx)

    instruction = opencode.await_args.args[1]
    assert "deploy/checkout-service/main" in instruction


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module, capability, key, text",
    [
        (resolve_target, "resolve_target", "resolution", "ARI-Agent-Test-Pipeline #9, started [ts:1791454828356]"),
        (inspect, "inspect", "findings", "#9 SUCCESS, started [ts:1791454828356], ran [dur:484357]"),
        (diagnose, "diagnose", "cause", "SUMMARY:\n#9 failed at [ts:1791454828356] after [dur:484357]"),
    ],
)
async def test_jenkins_times_are_converted_by_code_not_by_the_model(module, capability, key, text):
    opencode = AsyncMock(return_value={"text": text, "trace": _STUB_TRACE})
    ctx = _ctx(capability, results={}, tools={"opencode_config": Mock(), "opencode": opencode}, params={"instruction": "custom"})

    result = await module.run(ctx)

    instruction = opencode.await_args.args[1]
    assert instruction.startswith("custom") and "[ts:<milliseconds>]" in instruction
    assert "2026-10-08 10:20:28 UTC" in result[key]
    assert "[ts:" not in result[key] and "[dur:" not in result[key]
    if capability != "resolve_target":
        assert "8m 4s" in result[key]


@pytest.mark.asyncio
async def test_diagnose_returns_only_the_marked_cause_not_raw_narration():
    opencode = AsyncMock(
        return_value={
            "text": "Let's check the log.\nReading console output.\nSUMMARY:\nnpm test failed: 3 assertions.",
            "trace": _STUB_TRACE,
        }
    )
    ctx = _ctx(
        "diagnose",
        results={"resolve_target": {"resolution": "deploy/checkout-service/main #42"}},
        tools={"opencode_config": Mock(), "opencode": opencode},
    )

    result = await diagnose.run(ctx)

    assert result["cause"] == "npm test failed: 3 assertions."


@pytest.mark.asyncio
async def test_diagnose_issues_enforcement_followup_when_marker_missing():
    opencode = AsyncMock(
        side_effect=[
            {"text": "Reading the log now, looks like a timeout.", "trace": _STUB_TRACE},
            {"text": "Build timed out waiting for a test executor.", "trace": _STUB_TRACE},
        ]
    )
    ctx = _ctx("diagnose", results={}, tools={"opencode_config": Mock(), "opencode": opencode})

    result = await diagnose.run(ctx)

    assert result["cause"] == "Build timed out waiting for a test executor."
    assert opencode.await_count == 2
    _, kwargs = opencode.await_args_list[1]
    assert kwargs == {"continue_session": True}


@pytest.mark.asyncio
async def test_propose_action_extracts_the_proposal_json_into_a_pending_action():
    opencode = AsyncMock(
        return_value={
            "text": (
                "I'll trigger the deploy job.\n"
                "PROPOSAL_JSON:\n"
                '{"action": "trigger_build", "job": "deploy/checkout-service", '
                '"parameters": {"ENV": "staging"}, "reasoning": "user asked for staging"}'
            ),
            "trace": _STUB_TRACE,
        }
    )
    ctx = _ctx("propose_action", results={}, tools={"opencode_config": Mock(), "opencode": opencode})

    result = await propose_action.run(ctx)

    pending = result["pending_action"]
    assert pending["action"] == "trigger_build"
    assert pending["job"] == "deploy/checkout-service"
    assert pending["parameters"] == {"ENV": "staging"}
    assert pending["jenkins_url"] == _JENKINS_CONFIG["base_url"]
    assert "id" in pending and "created_at" in pending


@pytest.mark.asyncio
async def test_propose_action_flags_trigger_build_as_requiring_approval():
    opencode = AsyncMock(
        return_value={
            "text": (
                "PROPOSAL_JSON:\n"
                '{"action": "trigger_build", "job": "deploy/checkout-service", "parameters": {}}'
            ),
            "trace": _STUB_TRACE,
        }
    )
    ctx = _ctx("propose_action", results={}, tools={"opencode_config": Mock(), "opencode": opencode})

    result = await propose_action.run(ctx)

    assert result["requires_approval"] is True


@pytest.mark.asyncio
async def test_propose_action_flags_stop_build_as_requiring_approval_too():
    """Changed 2026-09-30. stop_build used to complete instead of pausing,
    on the theory that a conversational "yes" could confirm it. It could
    not: a completed task cannot be continued and a new task in the same
    context starts with no history, so nothing could recognise the "yes".
    Both actions now take the same hard gate."""
    opencode = AsyncMock(
        return_value={
            "text": (
                "PROPOSAL_JSON:\n"
                '{"action": "stop_build", "job": "deploy/checkout-service", "build_number": 42}'
            ),
            "trace": _STUB_TRACE,
        }
    )
    ctx = _ctx("propose_action", results={}, tools={"opencode_config": Mock(), "opencode": opencode})

    result = await propose_action.run(ctx)

    assert result["requires_approval"] is True


@pytest.mark.asyncio
async def test_propose_action_raises_clearly_when_no_proposal_json_found():
    opencode = AsyncMock(return_value={"text": "I couldn't figure out which job you mean.", "trace": _STUB_TRACE})
    ctx = _ctx("propose_action", results={}, tools={"opencode_config": Mock(), "opencode": opencode})

    with pytest.raises(RuntimeError, match="could not extract a PROPOSAL_JSON"):
        await propose_action.run(ctx)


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


@pytest.mark.asyncio
async def test_execute_action_triggers_via_opencode_with_exact_confirmed_parameters():
    opencode = AsyncMock(return_value={"text": "triggered", "trace": _STUB_TRACE})
    ctx = _ctx(
        "execute_action",
        results={},
        tools={"opencode_config": Mock(), "opencode": opencode},
        params={"action": "trigger_build", "job": "deploy/checkout-service", "parameters": {"ENV": "staging"}},
        confirmed=True,
    )

    result = await execute_action.run(ctx)

    instruction = opencode.await_args.args[1]
    assert "deploy/checkout-service" in instruction
    assert "ENV" in instruction and "staging" in instruction
    assert result["result"]["action"] == "trigger_build"


@pytest.mark.asyncio
async def test_a_trigger_is_not_sent_while_an_identical_build_runs():
    """2026-12-04: whether execute_action noticed a running build with the
    same parameters depended on the model; once it did and reported a
    trigger anyway, once it started duplicate build #14."""
    opencode = AsyncMock()
    matching = AsyncMock(return_value=[{"where": "running", "number": 13, "parameters": {"ENV": "staging"}}])
    params = {"action": "trigger_build", "job": "deploy/checkout-service", "parameters": {"ENV": "staging"}}
    ctx = _ctx("execute_action", results={}, confirmed=True, params=params, tools={
        "opencode_config": Mock(), "opencode": opencode, "jenkins_matching_builds": matching})

    result = (await execute_action.run(ctx))["result"]

    matching.assert_awaited_once_with(_JENKINS_CONFIG, "deploy/checkout-service", {"ENV": "staging"})
    opencode.assert_not_awaited()
    assert result["triggered"] is False
    assert "build #13 (running)" in result["outcome"]


@pytest.mark.asyncio
async def test_a_trigger_still_goes_ahead_when_the_duplicate_check_fails():
    opencode = AsyncMock(return_value={"text": "done", "trace": {**_STUB_TRACE, "tool_call_counts": {"jenkins_triggerBuild": 1}}})
    params = {"action": "trigger_build", "job": "deploy/checkout-service", "parameters": {}}
    ctx = _ctx("execute_action", results={}, confirmed=True, params=params, tools={
        "opencode_config": Mock(), "opencode": opencode,
        "jenkins_matching_builds": AsyncMock(side_effect=httpx.ConnectError("down"))})

    result = (await execute_action.run(ctx))["result"]

    assert result["triggered"] is True


@pytest.mark.asyncio
async def test_inspect_hands_the_live_activity_to_the_model(tmp_path):
    activity = AsyncMock(return_value={
        "running": [{"job": "NBC BIC Automation/NBC Stage", "number": 18397, "node": "Built-In Node", "started": 1764529380000}],
        "queue": [{"job": "NBC BIC Automation/NBC Stage", "why": "Build #18,397 is already in progress",
                   "blocked": True, "buildable": False, "stuck": False, "since": 1764529560000}],
    })
    opencode = AsyncMock(return_value={"text": "1 running", "trace": _STUB_TRACE})
    ctx = _ctx(
        "inspect",
        results={"resolve_target": {"resolution": "n/a"}},
        tools={"opencode_config": Mock(), "opencode": opencode, "jenkins_current_activity": activity},
    )
    ctx.workspace = str(tmp_path)

    await inspect.run(ctx)

    instruction = opencode.await_args.args[1]
    assert "Running builds: 1" in instruction
    assert "- NBC BIC Automation/NBC Stage #18397 on Built-In Node, started 2025-11-30" in instruction
    assert "Queue items: 1" in instruction
    assert "reason: Build #18,397 is already in progress" in instruction


@pytest.mark.asyncio
async def test_inspect_runs_without_the_activity_when_it_cannot_be_read(tmp_path):
    opencode = AsyncMock(return_value={"text": "ok", "trace": _STUB_TRACE})
    ctx = _ctx(
        "inspect",
        results={"resolve_target": {"resolution": "n/a"}},
        tools={"opencode_config": Mock(), "opencode": opencode,
               "jenkins_current_activity": AsyncMock(side_effect=httpx.ConnectError("down"))},
    )
    ctx.workspace = str(tmp_path)

    await inspect.run(ctx)

    assert "Live Jenkins activity" not in opencode.await_args.args[1]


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
async def test_a_trigger_reports_whether_trigger_build_was_actually_called():
    """2026-12-04: re-validation found an identical build already running and
    did not call triggerBuild, yet the reply said the build "has been
    triggered successfully"."""
    params = {"action": "trigger_build", "job": "deploy/checkout-service", "parameters": {"ENV": "staging"}}
    called = {**_STUB_TRACE, "tool_call_counts": {"jenkins_getJob": 1, "jenkins_triggerBuild": 1}}
    skipped = {**_STUB_TRACE, "tool_call_counts": {"jenkins_getJob": 1, "jenkins_getBuild": 1}}

    ctx = _ctx("execute_action", results={}, confirmed=True, params=params, tools={
        "opencode_config": Mock(), "opencode": AsyncMock(return_value={"text": "done", "trace": called})})
    assert (await execute_action.run(ctx))["result"]["triggered"] is True

    ctx = _ctx("execute_action", results={}, confirmed=True, params=params, tools={
        "opencode_config": Mock(),
        "opencode": AsyncMock(return_value={"text": "Build #10 with the same parameters is already running.", "trace": skipped}),
    })
    result = (await execute_action.run(ctx))["result"]
    assert result["triggered"] is False
    assert "NOT called" in result["outcome"]
    assert "already running" in result["outcome"]


@pytest.mark.asyncio
async def test_execute_action_refuses_trigger_build_without_the_structural_confirmed_flag():
    # The hard gate: even fully well-formed params (as if the planner had
    # somehow reconstructed them from a conversational "yes") must not be
    # enough on their own -- ctx.confirmed is what execute_action actually
    # checks, and the planner's own JSON output has no way to set it.
    opencode = AsyncMock(return_value={"text": "triggered", "trace": _STUB_TRACE})
    ctx = _ctx(
        "execute_action",
        results={},
        tools={"opencode_config": Mock(), "opencode": opencode},
        params={"action": "trigger_build", "job": "deploy/checkout-service", "parameters": {"ENV": "staging"}},
        confirmed=False,
    )

    with pytest.raises(RuntimeError, match="requires the structured confirm_pending_action"):
        await execute_action.run(ctx)
    opencode.assert_not_awaited()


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
        tools = {"opencode_config": Mock(), "opencode": AsyncMock(), "jenkins_stop_build": AsyncMock()}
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


def _trigger_ctx(opencode, matching):
    params = {"action": "trigger_build", "job": "deploy/checkout-service", "parameters": {"ENV": "staging"}}
    return _ctx("execute_action", results={}, confirmed=True, params=params, tools={
        "opencode_config": Mock(), "opencode": opencode, "jenkins_matching_builds": matching})


@pytest.fixture
def _no_landing_wait(monkeypatch):
    monkeypatch.setattr(execute_action, "LANDING_WAIT_SECONDS", 0)


@pytest.mark.asyncio
async def test_a_stalled_trigger_that_reached_jenkins_is_not_sent_again(_no_landing_wait):
    """2026-12-04: execute_action sat 226 s before calling triggerBuild."""
    opencode = AsyncMock(side_effect=opencode_cli.OpencodeStalled("printed nothing for 90s"))
    matching = AsyncMock(side_effect=[[], [{"where": "queued", "queue_id": 77, "parameters": {"ENV": "staging"}}]])

    result = (await execute_action.run(_trigger_ctx(opencode, matching)))["result"]

    assert opencode.await_count == 1
    assert result["triggered"] is True
    assert "queue item 77 (queued)" in result["outcome"] and "not sent again" in result["outcome"]


@pytest.mark.asyncio
async def test_a_stalled_trigger_that_never_reached_jenkins_is_run_once_more(_no_landing_wait):
    done = {"text": "triggered", "trace": {**_STUB_TRACE, "tool_call_counts": {"jenkins_triggerBuild": 1}}}
    opencode = AsyncMock(side_effect=[opencode_cli.OpencodeStalled("printed nothing for 90s"), done])
    matching = AsyncMock(return_value=[])

    result = (await execute_action.run(_trigger_ctx(opencode, matching)))["result"]

    assert opencode.await_count == 2
    assert result["triggered"] is True


@pytest.mark.asyncio
async def test_a_trigger_that_stalls_twice_without_landing_reports_nothing_started(_no_landing_wait):
    opencode = AsyncMock(side_effect=opencode_cli.OpencodeStalled("printed nothing for 90s"))
    matching = AsyncMock(return_value=[])

    result = (await execute_action.run(_trigger_ctx(opencode, matching)))["result"]

    assert opencode.await_count == 2
    assert result["triggered"] is False
    assert "stalled twice" in result["outcome"]


@pytest.mark.asyncio
async def test_a_stalled_trigger_whose_outcome_cannot_be_checked_is_not_retried(_no_landing_wait):
    opencode = AsyncMock(side_effect=opencode_cli.OpencodeStalled("printed nothing for 90s"))
    matching = AsyncMock(side_effect=[[], httpx.ConnectError("down")])

    with pytest.raises(RuntimeError, match="unknown"):
        await execute_action.run(_trigger_ctx(opencode, matching))
    assert opencode.await_count == 1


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
async def test_resolve_target_writes_the_job_index_and_names_the_matching_job(tmp_path):
    opencode = AsyncMock(return_value={"text": "found it", "trace": _STUB_TRACE})
    list_jobs = AsyncMock(return_value=_INDEX)
    ctx = _ctx(
        "resolve_target",
        results={},
        tools={
            "opencode_config": Mock(),
            "opencode": opencode,
            "jenkins_list_jobs": list_jobs,
            "jenkins_jobs_named_in": jenkins_rest.jobs_named_in,
        },
    )
    ctx.workspace = str(tmp_path)
    ctx.prompt = "Find the Jenkins job For-ARI-Jenkins-Agent-Testing-Do-Nothing. Which folder is it in?"

    await resolve_target.run(ctx)

    list_jobs.assert_awaited_once_with(_JENKINS_CONFIG)
    written = (tmp_path / resolve_target.JOB_INDEX_FILE).read_text().splitlines()
    assert "CI_Pipelines/Kservectl/For-ARI-Jenkins-Agent-Testing-Do-Nothing\tWorkflowJob" in written
    instruction = opencode.await_args.args[1]
    assert resolve_target.JOB_INDEX_FILE in instruction
    assert "- CI_Pipelines/Kservectl/For-ARI-Jenkins-Agent-Testing-Do-Nothing (WorkflowJob)" in instruction


@pytest.mark.asyncio
async def test_resolve_target_still_runs_when_the_job_index_cannot_be_built(tmp_path):
    opencode = AsyncMock(return_value={"text": "walked folders", "trace": _STUB_TRACE})
    ctx = _ctx(
        "resolve_target",
        results={},
        tools={
            "opencode_config": Mock(),
            "opencode": opencode,
            "jenkins_list_jobs": AsyncMock(side_effect=RuntimeError("connection refused")),
            "jenkins_jobs_named_in": jenkins_rest.jobs_named_in,
        },
    )
    ctx.workspace = str(tmp_path)

    result = await resolve_target.run(ctx)

    assert result["resolution"] == "walked folders"
    assert resolve_target.JOB_INDEX_FILE not in opencode.await_args.args[1]
    assert not (tmp_path / resolve_target.JOB_INDEX_FILE).exists()


def test_resolve_target_declares_the_job_index_tools():
    import yaml

    root = Path(__file__).resolve().parents[1] / "configs" / "jenkins"
    caps = yaml.safe_load((root / "capabilities.yaml").read_text())["capabilities"]
    tools = yaml.safe_load((root / "tools.yaml").read_text())["tools"]
    for name in ("jenkins_list_jobs", "jenkins_jobs_named_in"):
        assert name in caps["inspect"]["tools"]
        assert name in caps["resolve_target"]["tools"]
        assert tools[name]["module"] == "jenkins_agent.tools.jenkins_rest"


@pytest.mark.asyncio
async def test_inspect_builds_the_job_index_when_resolve_target_was_skipped(tmp_path):
    opencode = AsyncMock(return_value={"text": "status: SUCCESS", "trace": _STUB_TRACE})
    list_jobs = AsyncMock(return_value=_INDEX)
    ctx = _ctx(
        "inspect",
        results={},
        tools={
            "opencode_config": Mock(),
            "opencode": opencode,
            "jenkins_list_jobs": list_jobs,
            "jenkins_jobs_named_in": jenkins_rest.jobs_named_in,
        },
    )
    ctx.workspace = str(tmp_path)
    ctx.prompt = "What parameters does For-ARI-Jenkins-Agent-Testing-Do-Nothing take?"

    await inspect.run(ctx)

    list_jobs.assert_awaited_once()
    assert (tmp_path / resolve_target.JOB_INDEX_FILE).exists()
    assert "- CI_Pipelines/Kservectl/For-ARI-Jenkins-Agent-Testing-Do-Nothing (WorkflowJob)" in opencode.await_args.args[1]


@pytest.mark.asyncio
async def test_the_index_hint_counts_jobs_apart_from_folders(tmp_path):
    """2026-12-03: an answer said "148 jobs" while its own per-folder
    breakdown added up to 128; the 148 included the folders."""
    opencode = AsyncMock(return_value={"text": "3 entries", "trace": _STUB_TRACE})
    ctx = _ctx(
        "inspect",
        results={},
        tools={
            "opencode_config": Mock(),
            "opencode": opencode,
            "jenkins_list_jobs": AsyncMock(return_value=_INDEX),
            "jenkins_jobs_named_in": jenkins_rest.jobs_named_in,
        },
    )
    ctx.workspace = str(tmp_path)
    ctx.prompt = "How many Jenkins jobs are there?"

    await inspect.run(ctx)

    assert "3 entries (1 jobs and 2 folders or other containers)" in opencode.await_args.args[1]


@pytest.mark.asyncio
async def test_the_index_hint_gives_the_per_folder_job_counts(tmp_path):
    """2026-12-04: total 106 was right but the per-folder rows added up to
    96; the model had counted CI_Pipelines itself and got 76 instead of 86."""
    index = _INDEX + [
        {"full_name": "Jenkins-Backup", "name": "Jenkins-Backup", "kind": "FreeStyleProject", "container": False},
        {"full_name": "CI_Pipelines/other", "name": "other", "kind": "WorkflowJob", "container": False},
    ]
    opencode = AsyncMock(return_value={"text": "ok", "trace": _STUB_TRACE})
    ctx = _ctx(
        "inspect",
        results={},
        tools={
            "opencode_config": Mock(),
            "opencode": opencode,
            "jenkins_list_jobs": AsyncMock(return_value=index),
            "jenkins_jobs_named_in": jenkins_rest.jobs_named_in,
        },
    )
    ctx.workspace = str(tmp_path)
    ctx.prompt = "How many Jenkins jobs are there, by folder?"

    await inspect.run(ctx)

    assert "(top level): 1, CI_Pipelines: 2." in opencode.await_args.args[1]


@pytest.mark.asyncio
async def test_the_index_hint_lists_jobs_whose_latest_build_did_not_succeed(tmp_path):
    """2026-12-04: "which jobs failed recently?" took 50+ tool calls and 5
    minutes, pushed opencode to 2 GB, and named 7 jobs once and 2 the next
    time. The latest result of every job now comes with the index."""
    day = 1796300000000
    index = [
        {"full_name": "CI", "name": "CI", "kind": "Folder", "container": True},
        {"full_name": "CI/a", "name": "a", "kind": "WorkflowJob", "container": False,
         "last_number": 70, "last_result": "FAILURE", "last_time": day},
        {"full_name": "CI/b", "name": "b", "kind": "WorkflowJob", "container": False,
         "last_number": 9, "last_result": "SUCCESS", "last_time": day},
        {"full_name": "CI/c", "name": "c", "kind": "WorkflowJob", "container": False,
         "last_number": 1690, "last_result": "ABORTED", "last_time": day + 3600000},
        {"full_name": "CI/d", "name": "d", "kind": "WorkflowJob", "container": False,
         "last_number": None, "last_result": None, "last_time": None},
    ]
    opencode = AsyncMock(return_value={"text": "ok", "trace": _STUB_TRACE})
    ctx = _ctx(
        "inspect",
        results={},
        tools={
            "opencode_config": Mock(),
            "opencode": opencode,
            "jenkins_list_jobs": AsyncMock(return_value=index),
            "jenkins_jobs_named_in": jenkins_rest.jobs_named_in,
        },
    )
    ctx.workspace = str(tmp_path)
    ctx.prompt = "Which Jenkins jobs failed recently?"

    await inspect.run(ctx)

    instruction = opencode.await_args.args[1]
    assert "1 SUCCESS, 2 not SUCCESS, 1 with no completed build" in instruction
    assert instruction.index("- CI/c #1690: ABORTED") < instruction.index("- CI/a #70: FAILURE")
    assert "CI/b #9" not in instruction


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


@pytest.mark.asyncio
async def test_inspect_does_not_rebuild_the_index_after_resolve_target(tmp_path):
    opencode = AsyncMock(return_value={"text": "status: SUCCESS", "trace": _STUB_TRACE})
    list_jobs = AsyncMock(return_value=_INDEX)
    ctx = _ctx(
        "inspect",
        results={"resolve_target": {"resolution": "CI_Pipelines/Kservectl/For-ARI-Jenkins-Agent-Testing-Do-Nothing"}},
        tools={
            "opencode_config": Mock(),
            "opencode": opencode,
            "jenkins_list_jobs": list_jobs,
            "jenkins_jobs_named_in": jenkins_rest.jobs_named_in,
        },
    )
    ctx.workspace = str(tmp_path)

    await inspect.run(ctx)

    list_jobs.assert_not_awaited()
    assert resolve_target.JOB_INDEX_FILE not in opencode.await_args.args[1]
