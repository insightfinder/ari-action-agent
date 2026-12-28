import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cve_agent.tools import build  # noqa: E402

MISSING = (
    "[WARNING] The POM for com.acme:Util:jar:1.1.1 is missing, no dependency information available\n"
    "[ERROR] Failed to execute goal on project app: Could not resolve dependencies for project x:app:war:1\n"
    "[ERROR] \tCould not find artifact com.acme:Util:jar:1.1.1 in central (https://repo.maven.apache.org/maven2)\n"
    "[ERROR] \tCould not find artifact org.gone:lib:jar:2.0 in central"
)


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Runs `build_project` against scripted answers; returns the commands it ran."""
    @asynccontextmanager
    async def reserve(repo_url):
        yield "/cache"

    monkeypatch.setattr(build, "_cache_home", reserve)
    monkeypatch.setattr(build, "_build_cache_env", lambda home: {"HOME": home, "MAVEN_OPTS": "-Xmx2g"})
    ran = []

    async def start(answers, manifest="pom.xml", kind="maven"):
        async def run(workdir, *command, timeout, env=None):
            ran.append(command)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            assert env["HOME"] == "/cache"
            return answer

        monkeypatch.setattr(build, "run", run)
        return await build.build_project("https://github.com/acme/app", str(tmp_path), manifest, kind, 600), ran

    return start


@pytest.mark.asyncio
async def test_the_exit_code_decides(project):
    result, ran = await project([(0, "[ERROR] looks bad", "")])
    assert result["status"] == "ok" and ran == [("mvn", "-B", "-ntp", "clean", "test-compile")]
    assert (await project([(1, "BUILD SUCCESS", "")]))[0]["status"] == "error"
    assert (await project([(137, "", "")]))[0]["status"] == "killed"
    assert (await project([build.CommandTimeout("x")]))[0]["status"] == "timeout"


@pytest.mark.asyncio
async def test_an_internal_jar_kept_in_the_repository_is_installed(project, tmp_path):
    (tmp_path / "Util-1.1.1.jar").write_bytes(b"")
    result, ran = await project([(1, MISSING, ""), (0, "", ""), (0, "", "")])
    assert result["status"] == "ok" and len(ran) == 3
    assert {"install:install-file", "-DgroupId=com.acme", "-DartifactId=Util", "-Dversion=1.1.1"} <= set(ran[1])


@pytest.mark.asyncio
async def test_a_jar_that_does_not_help_is_installed_once(project, tmp_path):
    (tmp_path / "Util-1.1.1.jar").write_bytes(b"")
    result, ran = await project([(1, MISSING, ""), (0, "", ""), (1, MISSING, "")])
    assert result["status"] == "error" and len(ran) == 3


@pytest.mark.asyncio
async def test_other_ecosystems(project, tmp_path):
    (tmp_path / "package.json").write_text('{"scripts": {"build": "vite build", "typecheck": "tsc"}}')
    (tmp_path / "pnpm-lock.yaml").write_text("")
    _, ran = await project([(0, "", ""), (0, "", "")], "package.json", "npm")
    assert ran == [("pnpm", "install", "--frozen-lockfile", "--ignore-scripts"), ("pnpm", "run", "typecheck")]
    ran.clear()
    result, _ = await project([(1, "", "a.go:1:1: x")], "go.mod", "gomod")
    assert result["status"] == "error" and ran == [("go", "build", "./...")]


@pytest.mark.parametrize("users, arguments", [(object(), ("https://x/y",)), (None, ())])
def test_the_cache_is_reserved_on_branches_with_and_without_sandbox_users(monkeypatch, users, arguments):
    seen = []
    monkeypatch.setattr(build, "sandbox_user", users)
    monkeypatch.setattr(build, "reserve_build_cache_home", lambda *args: seen.append(args))
    build._cache_home("https://x/y")
    assert seen == [arguments]
