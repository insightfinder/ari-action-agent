"""Jenkins agent's own opencode wiring: which capability maps to which
scoped opencode agent, each agent's least-privilege permission block, and
the per-request opencode.json pointing at the target Jenkins's own MCP
server (https://plugins.jenkins.io/mcp-server/ — requires Jenkins
2.541.3+). The actual subprocess/event-parsing/tracing mechanics are
agent-kind-agnostic and live in common/opencode_runtime.py.

Neither Jenkins agent needs local shell or file access at all — there is
no repo, no code to edit; every real action goes through the Jenkins MCP
server. Locked down further than the oncall agents' opencode wiring
accordingly: edit and bash both denied outright, not just scoped.

Tool permissions are written out as explicit, exact tool names rather
than a `jenkins_*` wildcard. Newer plugin versions have a cancelBuild
tool, but stopping still goes through tools/jenkins_rest.py's direct-REST
`stop_build` from execute_action, so cancelBuild stays denied to every
agent.
"""

import json
import os
from pathlib import Path
from typing import Any

import structlog

from common.opencode_runtime import OpencodeStalled, merge_traces, run_opencode as _run_opencode  # noqa: F401  (re-exported)
from jenkins_agent.tools import jenkins_rest

logger = structlog.get_logger()

# Mirrors configs/jenkins/capabilities.yaml's capability→agent mapping.
# resolve_target/inspect/diagnose/propose_action all only ever need read
# access to Jenkins, so they share one scoped agent; execute_action is the
# only one that may call a mutating Jenkins MCP tool.
CAPABILITY_AGENTS = {
    "resolve_target": "ari-jenkins-read",
    "inspect": "ari-jenkins-read",
    "diagnose": "ari-jenkins-read",
    "propose_action": "ari-jenkins-read",
    "execute_action": "ari-jenkins-act",
}


READ_ONLY_AGENTS = frozenset({"ari-jenkins-read"})

# A read step that prints no opencode event for this long is killed and run
# once more in a fresh session (see common.opencode_runtime's
# _collect_with_idle_limit for why). Healthy steps print an event every few
# seconds; the stalls seen on 2026-12-04 lasted 210-285 s. ari-jenkins-act
# gets the same limit but is never rerun here: execute_action first checks
# Jenkins for the build the stalled run may already have started.
READ_IDLE_SECONDS = float(os.getenv("JENKINS_OPENCODE_IDLE_SECONDS", "90"))


def _no_delegation_tools() -> dict[str, bool]:
    """Same reasoning as the oncall agent's identical helper (see
    ari_oncall_agent/tools/opencode_cli.py) — opencode's built-in `task`
    subagent-delegation tool runs outside the delegating agent's own
    `permission` block entirely, so it's disabled explicitly on every
    agent here too, not just relied on as a global default."""
    return {"task": False}


_MCP_SERVER_NAME = "jenkins"

_MUTATING_TOOLS = ("triggerBuild", "updateBuild", "rebuildBuild", "replayBuild", "cancelBuild", "createPipeline")


def _jenkins_tools(**overrides: bool) -> dict[str, bool]:
    tools = {f"{_MCP_SERVER_NAME}_{name}": False for name in _MUTATING_TOOLS}
    tools.update({f"{_MCP_SERVER_NAME}_{name}": v for name, v in overrides.items()})
    return tools


_AGENT_DEFS = {
    "ari-jenkins-read": {
        "description": "Resolves targets, inspects status, diagnoses failures, and proposes actions "
        "against Jenkins. Read-only — cannot call a mutating Jenkins tool.",
        "mode": "primary",
        "permission": {"edit": "deny", "bash": "deny", "webfetch": "deny"},
        "tools": {**_no_delegation_tools(), **_jenkins_tools()},
    },
    "ari-jenkins-act": {
        "description": "The only agent allowed to trigger a Jenkins build. Runs strictly from a "
        "confirmed pending_action — see capabilities/execute_action.py.",
        "mode": "primary",
        "permission": {"edit": "deny", "bash": "deny", "webfetch": "deny"},
        "tools": {**_no_delegation_tools(), **_jenkins_tools(triggerBuild=True)},
    },
}


def _auth_header(auth: dict) -> str:
    import base64

    auth_type = auth.get("type", "api_token")
    if auth_type in ("api_token", "basic"):
        raw = f"{auth['user']}:{auth['token']}".encode()
        return f"Basic {base64.b64encode(raw).decode()}"
    if auth_type == "bearer":
        return f"Bearer {auth['token']}"
    raise ValueError(f"unsupported jenkins auth.type: {auth_type!r}")


def tls_env(jenkins: dict, workdir: str) -> dict[str, str]:
    """opencode is a Node CLI, so a per-request CA bundle/TLS-verification
    override (design requirement — internal Jenkins instances often run
    behind a private CA or self-signed cert) has to travel as Node's own
    env vars for the opencode subprocess, not opencode.json — passed as
    `extra_env` to common.opencode_runtime.run_opencode. Not yet verified
    against a real self-signed Jenkins; NODE_EXTRA_CA_CERTS/
    NODE_TLS_REJECT_UNAUTHORIZED are Node's own documented mechanisms, but
    this hasn't been exercised against opencode's actual MCP HTTP client.
    """
    env: dict[str, str] = {}
    if jenkins.get("ca_bundle"):
        ca_path = Path(workdir) / "jenkins-ca.pem"
        ca_path.write_text(jenkins["ca_bundle"])
        env["NODE_EXTRA_CA_CERTS"] = str(ca_path)
    if jenkins.get("verify_tls") is False:
        env["NODE_TLS_REJECT_UNAUTHORIZED"] = "0"
    return env


def write_config(workdir: str, llm: dict, jenkins: dict) -> str:
    """Writes a per-request opencode.json into the (repo-less) sandbox
    workspace. Called once, before the first opencode invocation. Torn
    down with the rest of the sandbox in cleanup_workspace.
    """
    config: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {llm["provider"]: {"options": {"apiKey": llm["api_key"]}}},
        "tools": {"task": False, **_jenkins_tools()},
        "agent": _AGENT_DEFS,
        "mcp": {
            "jenkins": {
                "type": "remote",
                "url": f"{jenkins['base_url'].rstrip('/')}/mcp-server/mcp",
                "enabled": True,
                "oauth": False,
                "headers": {"Authorization": _auth_header(jenkins["auth"])},
            }
        },
    }

    path = Path(workdir) / "opencode.json"
    path.write_text(json.dumps(config, indent=2))
    return str(path)


def deny_tools_not_marked_read_only(config_path: Path, mcp_tools: list[dict]) -> list[str]:
    """Adds an exact-name `False` for every tool the plugin does not mark
    readOnlyHint, in the global block and every agent block, without
    overriding an entry already there (ari-jenkins-act keeps triggerBuild).

    _MUTATING_TOOLS alone is a list of the tools known when it was written:
    a plugin upgrade added cancelBuild and createPipeline, and on 2026-12-03
    resolve_target called cancelBuild on three running builds before any
    proposal was shown. A `jenkins_*` wildcard is not an option (see
    test_no_tools_permission_anywhere_uses_a_wildcard), so the live tool
    list supplies the exact names instead."""
    denied = sorted(
        f"{_MCP_SERVER_NAME}_{tool['name']}"
        for tool in mcp_tools
        if tool.get("name") and (tool.get("annotations") or {}).get("readOnlyHint") is not True
    )
    cfg = json.loads(config_path.read_text())
    for block in [cfg["tools"]] + [definition["tools"] for definition in cfg["agent"].values()]:
        for name in denied:
            block.setdefault(name, False)
    config_path.write_text(json.dumps(cfg, indent=2))
    return denied


def forbidden_calls(config_path: Path, agent: str, tool_call_counts: dict) -> list[str]:
    """Tools this run called although its config denied them."""
    cfg = json.loads(config_path.read_text())
    effective = {**cfg.get("tools", {}), **cfg.get("agent", {}).get(agent, {}).get("tools", {})}
    return sorted(name for name in tool_call_counts if effective.get(name) is False)


async def _deny_live_unmarked_tools(ctx, config_path: Path) -> None:
    try:
        mcp_tools = await jenkins_rest.list_mcp_tools(ctx.config["jenkins"])
    except Exception as exc:
        logger.warning(
            "jenkins_mcp_tool_list_failed",
            request_id=ctx.request_id,
            capability=ctx.capability,
            error=f"{type(exc).__name__}: {exc}",
        )
        return
    denied = deny_tools_not_marked_read_only(config_path, mcp_tools)
    unknown = sorted(set(denied) - {f"{_MCP_SERVER_NAME}_{name}" for name in _MUTATING_TOOLS})
    logger.info(
        "jenkins_mcp_tools_denied",
        request_id=ctx.request_id,
        capability=ctx.capability,
        tools=len(mcp_tools),
        denied=denied,
        not_in_static_list=unknown,
    )


async def run_opencode(ctx, instruction: str, *, continue_session: bool | None = None) -> dict:
    """Thin wrapper over common.opencode_runtime.run_opencode: resolves
    this agent kind's opencode agent name for the calling capability, plus
    this request's TLS env overrides. Every capability calls it the same
    way:

        result = await ctx.tool("opencode")(ctx, "<instruction>")

    Before the run, every tool the live plugin does not mark read-only is
    denied by exact name; after it, a call to any denied tool fails the step
    so nothing is built on top of a change nobody approved."""
    agent = CAPABILITY_AGENTS[ctx.capability]
    config_path = Path(ctx.workspace) / "opencode.json"
    if config_path.exists():
        await _deny_live_unmarked_tools(ctx, config_path)
    env = tls_env(ctx.config["jenkins"], ctx.repo_dir)
    if agent in READ_ONLY_AGENTS:
        try:
            result = await _run_opencode(
                ctx, instruction, agent, continue_session=continue_session, extra_env=env or None,
                idle_seconds=READ_IDLE_SECONDS,
            )
        except OpencodeStalled as exc:
            logger.warning("jenkins_opencode_rerun", request_id=ctx.request_id, capability=ctx.capability, reason=str(exc))
            result = await _run_opencode(
                ctx, instruction, agent, continue_session=False, extra_env=env or None,
                idle_seconds=READ_IDLE_SECONDS,
            )
    else:
        result = await _run_opencode(
            ctx, instruction, agent, continue_session=continue_session, extra_env=env or None,
            idle_seconds=READ_IDLE_SECONDS,
        )
    if config_path.exists():
        called = forbidden_calls(config_path, agent, result.get("trace", {}).get("tool_call_counts", {}))
        if called:
            logger.error(
                "jenkins_denied_tool_called",
                request_id=ctx.request_id,
                capability=ctx.capability,
                agent=agent,
                tools=called,
            )
            raise RuntimeError(
                f"opencode ({agent}) called {', '.join(called)} although this step may not change Jenkins; "
                "the change may already have happened on the Jenkins side and must be checked there"
            )
    return result
