"""Builds the checkout with fixed commands and reads their exit code, so the
result never rests on what a model says about a build."""

import json
import os
import re
import time

from ari_oncall_agent.tools.build_cache import reserve_build_cache_home
from ari_oncall_agent.tools.opencode_cli import _build_cache_env
from common.redaction import redact_secrets

from .workdir import CommandTimeout, run, sandbox_user

# Installing one internal artifact can reveal the next missing one.
_INSTALL_ROUNDS = 4
_MIN_SECONDS = 30
_MISSING = re.compile(r"(?:Could not find artifact|Failure to find|The POM for|artifact)\s+([\w.-]+):([\w.-]+):jar:([\w.-]+?)(?=[\s,]|$)")
_SKIPPED_FOLDERS = {".git", "target", "build", "node_modules"}


def _cache_home(repo_url: str):
    # One cache per repository came with the sandbox users (II-25859).
    return reserve_build_cache_home(repo_url) if sandbox_user else reserve_build_cache_home()


def _missing_artifacts(output: str) -> list[tuple[str, str, str]]:
    return list(dict.fromkeys(_MISSING.findall(output)))


def _vendored_jar(workdir: str, artifact: str, version: str) -> str | None:
    for folder, names, files in os.walk(workdir):
        names[:] = sorted(name for name in names if name not in _SKIPPED_FOLDERS)
        path = os.path.join(folder, f"{artifact}-{version}.jar")
        if os.path.basename(path) in files and not os.path.islink(path):
            return path
    return None


def _npm_commands(cwd: str) -> list[tuple[str, ...]]:
    tool = "pnpm" if os.path.exists(os.path.join(cwd, "pnpm-lock.yaml")) else "npm"
    if tool == "pnpm":
        install = ("pnpm", "install", "--frozen-lockfile", "--ignore-scripts")
    elif os.path.exists(os.path.join(cwd, "package-lock.json")):
        install = ("npm", "ci", "--ignore-scripts")
    else:
        install = ("npm", "install", "--ignore-scripts", "--no-package-lock")
    with open(os.path.join(cwd, "package.json"), encoding="utf-8") as handle:
        scripts = json.load(handle).get("scripts") or {}
    check = next((name for name in ("typecheck", "type-check", "check-types", "build") if name in scripts), None)
    return [install, *([(tool, "run", check)] if check else [])]


def _commands(cwd: str, manifest: str, kind: str) -> list[tuple[str, ...]]:
    if kind == "maven":
        return [("mvn", "-B", "-ntp", "clean", "test-compile")]
    if kind == "gomod":
        return [("go", "build", "./..."), ("go", "vet", "./...")]
    if kind == "npm":
        return _npm_commands(cwd)
    return [("python3", "-m", "pip", "install", "--dry-run", "--ignore-installed", "-r", os.path.basename(manifest))]


async def build_project(repo_url: str, workdir: str, manifest: str, kind: str, timeout: float) -> dict:
    """Compiles without running tests. `status` is ok, error or timeout."""
    deadline = time.monotonic() + timeout
    cwd = os.path.join(workdir, os.path.dirname(manifest))
    async with _cache_home(repo_url) as home:
        env = {**_build_cache_env(home), "CI": "true", "GOFLAGS": "-modcacherw", "GOTOOLCHAIN": "auto"}

        async def execute(command: tuple[str, ...], folder: str = cwd) -> tuple[int, str]:
            left = max(_MIN_SECONDS, deadline - time.monotonic())
            code, out, err = await run(folder, *command, timeout=left, env=env)
            return code, redact_secrets(f"{out}\n{err}".strip())

        installed: set[tuple[str, str, str]] = set()
        command, output = (), ""
        try:
            for command in _commands(cwd, manifest, kind):
                for _ in range(_INSTALL_ROUNDS):
                    code, output = await execute(command)
                    wanted = [a for a in _missing_artifacts(output) if a not in installed] if code and kind == "maven" else []
                    jars = {a: jar for a in wanted if (jar := _vendored_jar(workdir, a[1], a[2]))}
                    if not jars:
                        break
                    for (group, artifact, version), jar in jars.items():
                        await execute((
                            "mvn", "-B", "-q", "install:install-file", f"-Dfile={jar}", f"-DgroupId={group}",
                            f"-DartifactId={artifact}", f"-Dversion={version}", "-Dpackaging=jar",
                        ))
                    installed.update(jars)
                if code:
                    # Killed by a signal (137 through a shell): out of memory, not a verdict on the change.
                    status = "killed" if code < 0 or code == 137 else "error"
                    return {"status": status, "command": " ".join(command), "output": output}
        except CommandTimeout:
            return {"status": "timeout", "command": " ".join(command), "output": output}
    return {"status": "ok", "command": " ".join(command), "output": output}


async def resolved_versions(
    repo_url: str, workdir: str, manifest: str, packages: list[str], timeout: float
) -> dict[str, list[str]] | None:
    """The versions Maven really uses, whatever the pom suggests. None when it
    could not say."""
    if timeout < _MIN_SECONDS:
        return None
    async with _cache_home(repo_url) as home:
        env = {**_build_cache_env(home), "CI": "true"}
        try:
            code, out, _ = await run(
                os.path.join(workdir, os.path.dirname(manifest)), "mvn", "-B", "-ntp", "dependency:tree",
                f"-Dincludes={','.join(packages)}", timeout=timeout, env=env)
        except CommandTimeout:
            return None
    if code:
        return None
    found: dict[str, list[str]] = {}
    for package in packages:
        # group:artifact:type[:classifier]:version:scope
        rows = re.findall(rf"(?<![\w.-]){re.escape(package)}:([\w.:-]+)", out)
        found[package] = sorted({row.split(":")[-2] for row in rows if row.count(":") >= 2})
    return found


def _baseline_path(workdir: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(workdir)), "baseline")


async def add_baseline(workdir: str) -> str:
    """A second checkout of the branch as it was before the edit. Beside the
    first one, so the edit is never touched, whatever happens to this step."""
    await remove_baseline(workdir)
    path = _baseline_path(workdir)
    code, _, err = await run(workdir, "git", "worktree", "add", "--detach", path, "HEAD", timeout=300)
    if code:
        raise RuntimeError(f"git worktree add failed: {redact_secrets(err[-500:])}")
    return path


async def remove_baseline(workdir: str) -> None:
    await run(workdir, "git", "worktree", "remove", "--force", _baseline_path(workdir), timeout=120)
    await run(workdir, "git", "worktree", "prune", timeout=30)
