"""common/sandbox_user.py and the places that use it (II-25859): repository
code runs as an unprivileged uid with none of the worker's secrets.

These tests never need root: chown and the uid-killing helper are replaced
by recorders, and a lease is either faked (by setting the context variable)
or taken with `_is_root` patched."""

import asyncio
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from common import sandbox_user  # noqa: E402
from common.capabilities_base import StepContext  # noqa: E402
from common.settings import get_settings  # noqa: E402


@pytest.fixture
def recorders(monkeypatch):
    chowned: list[tuple[str, int, int]] = []
    killed: list[int] = []
    monkeypatch.setattr(
        sandbox_user.os, "lchown", lambda path, uid, gid: chowned.append((str(path), uid, gid)), raising=False
    )
    monkeypatch.setattr(sandbox_user, "kill_uid_processes", lambda uid, gid: killed.append(uid))
    return chowned, killed


@pytest.fixture
def uid_range(monkeypatch):
    monkeypatch.setenv("SANDBOX_UID_RANGE", "30000-30001")
    monkeypatch.setattr(sandbox_user, "_is_root", lambda: True)
    monkeypatch.setattr(sandbox_user, "_pool", sandbox_user._Pool())
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@contextmanager
def fake_lease(workspace, uid=30000):
    token = sandbox_user._current.set(sandbox_user.SandboxUser(uid=uid, gid=uid, workspace=str(workspace)))
    try:
        yield
    finally:
        sandbox_user._current.reset(token)


def test_parse_uid_range():
    assert sandbox_user.parse_uid_range("") == []
    assert sandbox_user.parse_uid_range("20000") == [20000]
    assert sandbox_user.parse_uid_range("20000-20002") == [20000, 20001, 20002]
    with pytest.raises(ValueError):
        sandbox_user.parse_uid_range("20002-20000")
    with pytest.raises(ValueError):
        sandbox_user.parse_uid_range("0-3")


def test_disabled_without_a_range_or_without_root(monkeypatch):
    monkeypatch.setenv("SANDBOX_UID_RANGE", "")
    monkeypatch.setattr(sandbox_user, "_is_root", lambda: True)
    get_settings.cache_clear()
    assert not sandbox_user.enabled()

    monkeypatch.setenv("SANDBOX_UID_RANGE", "20000-20001")
    monkeypatch.setattr(sandbox_user, "_is_root", lambda: False)
    get_settings.cache_clear()
    assert not sandbox_user.enabled()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_a_disabled_lease_changes_nothing(monkeypatch, tmp_path, recorders):
    monkeypatch.setenv("SANDBOX_UID_RANGE", "")
    get_settings.cache_clear()
    async with sandbox_user.lease(str(tmp_path)) as user:
        assert user is None
        assert sandbox_user.current() is None
        assert sandbox_user.subprocess_kwargs() == {}
    assert recorders == ([], [])
    get_settings.cache_clear()


def test_escaping_symlinks_are_removed_and_internal_ones_kept(tmp_path):
    root = tmp_path / "ws"
    (root / "repo" / "src").mkdir(parents=True)
    (root / "repo" / "src" / "a.py").write_text("x = 1\n")
    outside = tmp_path / "secret"
    outside.write_text("do not read")
    (root / ".opencode-state").symlink_to(tmp_path)
    (root / "repo" / "leak").symlink_to(outside)
    (root / "repo" / "proc").symlink_to("/proc/1/environ")
    (root / "repo" / "inside").symlink_to(root / "repo" / "src" / "a.py")
    (root / "repo" / "relative").symlink_to("src")

    removed = sandbox_user.remove_escaping_symlinks(str(root))

    assert sorted(Path(p).name for p in removed) == [".opencode-state", "leak", "proc"]
    assert (root / "repo" / "inside").is_symlink()
    assert (root / "repo" / "relative").is_symlink()
    assert outside.read_text() == "do not read"


def test_a_workspace_that_is_itself_a_link_is_refused(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with pytest.raises(RuntimeError):
        sandbox_user.remove_escaping_symlinks(str(tmp_path / "link"))
    with pytest.raises(RuntimeError):
        sandbox_user.chown_tree(str(tmp_path / "link"), 1, 1)


def test_chown_tree_never_follows_a_link(tmp_path, recorders):
    chowned, _ = recorders
    root = tmp_path / "ws"
    (root / "d").mkdir(parents=True)
    (root / "d" / "f").write_text("x")
    (root / "to-etc").symlink_to("/etc")

    sandbox_user.chown_tree(str(root), 30000, 30000)

    paths = {Path(p).relative_to(tmp_path).as_posix() for p, _, _ in chowned}
    assert paths == {"ws", "ws/d", "ws/d/f", "ws/to-etc"}
    assert all(uid == 30000 and gid == 30000 for _, uid, gid in chowned)
    assert oct(root.stat().st_mode & 0o777) == oct(0o700)


@pytest.mark.asyncio
async def test_a_lease_hands_the_workspace_over_and_kills_the_uid_on_both_ends(tmp_path, uid_range, recorders):
    chowned, killed = recorders
    workspace = tmp_path / "req"
    (workspace / "repo").mkdir(parents=True)
    (workspace / "repo" / "escape").symlink_to("/root")

    async with sandbox_user.lease(str(workspace)) as user:
        assert user.uid == 30000
        assert sandbox_user.current() == user
        assert killed == [30000]
        assert not (workspace / "repo" / "escape").exists(follow_symlinks=False)
        assert (str(workspace), 30000, 30000) in chowned
        assert sandbox_user.subprocess_kwargs() == {
            "user": 30000, "group": 30000, "extra_groups": [], "umask": 0o077,
        }

    assert sandbox_user.current() is None
    assert killed == [30000, 30000]


@pytest.mark.asyncio
async def test_concurrent_steps_get_different_uids_and_a_full_pool_waits(tmp_path, uid_range, recorders):
    entered: list[int] = []
    release = asyncio.Event()

    async def step(name):
        async with sandbox_user.lease(str(tmp_path / name)) as user:
            entered.append(user.uid)
            await release.wait()

    tasks = [asyncio.create_task(step(n)) for n in ("a", "b", "c")]
    for _ in range(200):
        if len(entered) >= 2:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    assert sorted(entered) == [30000, 30001]

    release.set()
    await asyncio.gather(*tasks)
    assert len(entered) == 3


def test_zombies_do_not_count_as_survivors(tmp_path):
    def proc(pid, state, uid):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "status").write_text(
            f"Name:\tx\nState:\t{state} (x)\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n"
        )

    proc(1, "S", 0)
    proc(42, "Z", 20015)
    assert not sandbox_user._uid_has_processes(20015, proc_root=str(tmp_path))
    proc(43, "S", 20015)
    assert sandbox_user._uid_has_processes(20015, proc_root=str(tmp_path))
    assert not sandbox_user._uid_has_processes(20001, proc_root=str(tmp_path))


def test_child_env_drops_service_secrets_and_sets_home():
    env = {"PATH": "/usr/bin", "TEMPORAL_PAYLOAD_ENCRYPTION_KEY": "k", "AGENT_API_KEYS": "a", "HOME": "/root"}
    cleaned = sandbox_user.child_env(env, home="/nonexistent")
    assert cleaned == {"PATH": "/usr/bin", "HOME": "/nonexistent"}


def test_runs_sandboxed_only_inside_the_lease_workspace(tmp_path):
    workspace = tmp_path / "req"
    (workspace / "repo").mkdir(parents=True)
    assert not sandbox_user.runs_sandboxed(str(workspace / "repo"))
    with fake_lease(workspace):
        assert sandbox_user.runs_sandboxed(str(workspace / "repo"))
        assert sandbox_user.runs_sandboxed(str(workspace))
        assert not sandbox_user.runs_sandboxed(str(tmp_path / "req-other"))
        assert not sandbox_user.runs_sandboxed(None)


def test_a_checkout_replaced_by_an_outside_link_still_runs_sandboxed(tmp_path):
    # Repository code can swap <workspace>/repo for a link to a directory of
    # its own (say under /tmp) with a hostile .git/config; git must still
    # run as the uid there, never as root.
    workspace = tmp_path / "req"
    workspace.mkdir()
    evil = tmp_path / "evil"
    evil.mkdir()
    (workspace / "repo").symlink_to(evil)
    with fake_lease(workspace):
        assert sandbox_user.runs_sandboxed(str(workspace / "repo"))


# --- git_ops ---------------------------------------------------------------


class _FakeProc:
    returncode = 0
    pid = 1

    async def communicate(self):
        return b"", b""


@pytest.mark.asyncio
async def test_git_in_the_checkout_runs_as_the_lease_uid_without_service_secrets(tmp_path, monkeypatch):
    from ari_oncall_agent.tools import git_ops

    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return _FakeProc()

    reaped = []

    async def fake_reap():
        reaped.append(True)

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(git_ops.subprocess_watch, "communicate", lambda proc: proc.communicate())
    monkeypatch.setattr(sandbox_user, "reap", fake_reap)
    monkeypatch.setenv("TEMPORAL_PAYLOAD_ENCRYPTION_KEY", "secret")

    workspace = tmp_path / "req"
    repo = workspace / "repo"
    repo.mkdir(parents=True)
    with fake_lease(workspace):
        await git_ops.diff(str(repo))

    args, kwargs = calls[0]
    assert args[:5] == ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
    assert args[5:] == ("diff", "HEAD")
    assert kwargs["user"] == 30000 and kwargs["group"] == 30000 and kwargs["extra_groups"] == []
    assert "TEMPORAL_PAYLOAD_ENCRYPTION_KEY" not in kwargs["env"]
    assert kwargs["env"]["HOME"] == "/nonexistent"
    assert reaped == [True]


@pytest.mark.asyncio
async def test_git_outside_a_lease_is_unchanged(tmp_path, monkeypatch):
    from ari_oncall_agent.tools import git_ops

    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return _FakeProc()

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(git_ops.subprocess_watch, "communicate", lambda proc: proc.communicate())

    await git_ops.diff(str(tmp_path))

    args, kwargs = calls[0]
    assert args == ("git", "diff", "HEAD")
    assert "user" not in kwargs


@pytest.mark.asyncio
async def test_the_mirror_is_read_as_the_worker_even_under_a_lease(tmp_path, monkeypatch):
    from ari_oncall_agent.tools import git_ops

    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        proc = _FakeProc()
        return proc

    monkeypatch.setattr(git_ops.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(git_ops.subprocess_watch, "communicate", lambda proc: proc.communicate())

    mirror = tmp_path / "repo-cache" / "abc"
    mirror.mkdir(parents=True)
    with fake_lease(tmp_path / "sandbox" / "req"):
        await git_ops.default_branch(str(mirror))

    args, kwargs = calls[0]
    assert args[:2] == ("git", "symbolic-ref")
    assert "user" not in kwargs


@pytest.mark.asyncio
async def test_a_clone_from_the_mirror_shares_no_inode_with_it(tmp_path):
    # Without --no-hardlinks a local clone hardlinks the mirror's objects,
    # and handing the checkout to a sandbox uid would hand it the mirror's
    # objects too.
    from ari_oncall_agent.tools import git_ops

    source = tmp_path / "source"
    source.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        ["-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init"],
    ):
        subprocess.run(["git", *args], cwd=source, check=True, capture_output=True)
    mirror = tmp_path / "mirror"
    subprocess.run(["git", "clone", "-q", "--mirror", str(source), str(mirror)], check=True, capture_output=True)
    workspace = tmp_path / "ws"
    workspace.mkdir()

    dest = await git_ops.clone({"url": str(mirror), "ref": "main"}, str(workspace))

    mirror_inodes = {p.stat().st_ino for p in (mirror / "objects").rglob("*") if p.is_file()}
    clone_inodes = {p.stat().st_ino for p in (Path(dest) / ".git" / "objects").rglob("*") if p.is_file()}
    assert mirror_inodes and clone_inodes
    assert not mirror_inodes & clone_inodes


@pytest.mark.asyncio
async def test_a_push_deploy_key_is_written_beside_the_checkout_and_removed(tmp_path, monkeypatch):
    from ari_oncall_agent.tools import git_ops

    seen = {}

    async def fake_spawn_git(*args, cwd=None, env=None, **kwargs):
        key_path = env["GIT_SSH_COMMAND"].split(" -i ", 1)[1].split(" ", 1)[0]
        seen["key_path"] = key_path
        seen["existed"] = os.path.exists(key_path)
        seen["ssh"] = env["GIT_SSH_COMMAND"]
        return _FakeProc()

    monkeypatch.setattr(git_ops, "_spawn_git", fake_spawn_git)
    monkeypatch.setattr(git_ops.subprocess_watch, "communicate", lambda proc: proc.communicate())

    repo = tmp_path / "ws" / "repo"
    repo.mkdir(parents=True)
    await git_ops.push(str(repo), {"url": "git@github.com:o/r.git", "ssh_key": "KEY"}, "ari/fix")

    assert seen["existed"]
    assert Path(seen["key_path"]).parent == repo.parent
    assert not os.path.exists(seen["key_path"])
    assert "UserKnownHostsFile=/dev/null" in seen["ssh"]
    assert list(repo.iterdir()) == []


# --- build cache -----------------------------------------------------------


@pytest.mark.asyncio
async def test_each_repository_gets_its_own_build_cache_home(tmp_path, monkeypatch):
    from ari_oncall_agent.tools.build_cache import reserve_build_cache_home

    monkeypatch.setenv("BUILD_CACHE_ROOT", str(tmp_path / "build-cache"))
    get_settings.cache_clear()
    try:
        async with reserve_build_cache_home("https://github.com/a/one") as one:
            pass
        async with reserve_build_cache_home("https://github.com/a/two") as two:
            pass
        async with reserve_build_cache_home() as shared:
            pass
    finally:
        get_settings.cache_clear()

    assert Path(one).parent == Path(two).parent == tmp_path / "build-cache"
    assert one != two
    assert Path(one).name.startswith("repo-") and Path(one).is_dir()
    assert shared == str(tmp_path / "build-cache")


@pytest.mark.asyncio
async def test_a_leased_build_cache_home_is_cleaned_and_handed_to_the_uid(tmp_path, monkeypatch, recorders):
    from ari_oncall_agent.tools.build_cache import repo_cache_dir_name, reserve_build_cache_home

    chowned, _ = recorders
    root = tmp_path / "build-cache"
    home = root / repo_cache_dir_name("https://github.com/a/one")
    (home / ".m2").mkdir(parents=True)
    (home / ".m2" / "settings.xml").symlink_to("/root/.ssh/id_rsa")
    monkeypatch.setenv("BUILD_CACHE_ROOT", str(root))
    get_settings.cache_clear()
    try:
        with fake_lease(tmp_path / "ws"):
            async with reserve_build_cache_home("https://github.com/a/one") as got:
                assert got == str(home)
    finally:
        get_settings.cache_clear()

    assert not (home / ".m2" / "settings.xml").exists(follow_symlinks=False)
    assert (str(home), 30000, 30000) in chowned
    assert (str(root), 30000, 30000) not in chowned


# --- opencode --------------------------------------------------------------


class _FakeOpencode:
    returncode = 0
    pid = 2

    async def communicate(self):
        return b"", b""


@pytest.mark.asyncio
async def test_opencode_runs_as_the_lease_uid_with_a_home_of_its_own(tmp_path, monkeypatch, recorders):
    from common.opencode_runtime import run_opencode

    captured = {}

    async def fake_exec(*args, **kwargs):
        captured.update(kwargs)
        return _FakeOpencode()

    reaped = []

    async def fake_reap():
        reaped.append(True)

    monkeypatch.setattr("common.opencode_runtime.asyncio.create_subprocess_exec", fake_exec)
    monkeypatch.setattr(sandbox_user, "reap", fake_reap)
    monkeypatch.setenv("TEMPORAL_PAYLOAD_ENCRYPTION_KEY", "secret")

    workspace = tmp_path / "req"
    workspace.mkdir()
    (workspace / ".opencode-state").symlink_to("/root")
    ctx = StepContext(
        request_id="req-1",
        workspace=str(workspace),
        prompt="fix",
        config={"llm": {"provider": "anthropic", "api_key": "sk-x", "model": "m"}},
        capability="verify",
        params={},
        results={},
    )
    with fake_lease(workspace):
        await run_opencode(ctx, "verify", "ari-verify")

    state = workspace / ".opencode-state"
    assert state.is_dir() and not state.is_symlink()
    assert captured["user"] == 30000 and captured["extra_groups"] == []
    assert captured["env"]["HOME"] == str(state / "home")
    assert "TEMPORAL_PAYLOAD_ENCRYPTION_KEY" not in captured["env"]
    assert reaped == [True]
