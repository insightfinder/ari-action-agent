"""Runs repository code as an unprivileged user that holds none of the
worker's secrets (II-25859).

`verify` runs the target repository's own build, and in the hosted product
anyone can register an account and point the agent at a repository they
wrote. Before this module that build ran as root, in the same process tree
as the worker, so it could read `/proc/<worker>/environ` (the Temporal
payload encryption key, the agent's API keys), every other repository's
mirror in the repo cache, and the shared build cache other tenants' runs
reuse. See the 2026-12-03 security assessment, findings F1-F4.

The boundary is a Linux uid, not the pod. The worker keeps running as root
(it needs CAP_SETUID/CAP_SETGID to drop to another uid), and every process
that reads or executes repository content runs as one uid from a small
pool, `SANDBOX_UID_RANGE` (Dockerfile.oncall creates those users):

- `lease(workspace)` gives one step (one Temporal activity) a uid nobody
  else is using, hands the request's workspace to it (0700) and records it
  in a context variable; every subprocess the step starts in that workspace
  (opencode, and the git commands in tools/git_ops.py) picks it up through
  `subprocess_kwargs()`.
- When a sandboxed subprocess ends, and when the lease ends, every process
  that uid still has is killed (`reap`). A build can leave a daemon behind;
  without this it would still be running when the next tenant's step is
  given the same uid, or while the worker writes into the workspace.
- Before the worker (root) writes into or reads from a workspace that
  repository code has had access to, `prepare_for_root` reaps the uid and
  removes every symlink that points outside the workspace. Otherwise a
  build could plant `.opencode-state -> /root` and have root write, chown or
  read through it.

With no range configured, or when the process is not root (local
development, the k8s and jenkins kinds, self-hosted setups that run the
worker unprivileged), every function here is a no-op and behavior is
unchanged.

Accepted, by design: the opencode process itself runs as the leased uid and
must read the request's own LLM key, so repository code can read that key
too (finding F5). The repository and the key belong to the same customer.
"""

import asyncio
import contextvars
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass

import structlog

from .settings import get_settings

logger = structlog.get_logger()

# The worker's own service credentials. Never handed to a process that runs
# repository code, sandboxed or not.
SERVICE_SECRET_ENV = (
    "AGENT_API_KEYS",
    "TEMPORAL_API_KEY",
    "TEMPORAL_PAYLOAD_ENCRYPTION_KEY",
    "GITHUB_PAT",
    "GITHUB_TOKEN",
    "GH_TOKEN",
)

# Each sandboxed process runs with this umask, so what it creates is readable
# by its own uid only.
_UMASK = 0o077
_REAP_ROUNDS = 5


@dataclass(frozen=True)
class SandboxUser:
    uid: int
    gid: int
    workspace: str


_current: contextvars.ContextVar[SandboxUser | None] = contextvars.ContextVar("ari_sandbox_user", default=None)


def parse_uid_range(value: str) -> list[int]:
    """`"20000-20015"` -> [20000, ..., 20015]; `""` -> []. A single uid
    (`"20000"`) is a pool of one."""
    value = (value or "").strip()
    if not value:
        return []
    low, _, high = value.partition("-")
    first = int(low)
    last = int(high) if high else first
    if first <= 0 or last < first:
        raise ValueError(f"invalid SANDBOX_UID_RANGE {value!r}")
    return list(range(first, last + 1))


def _is_root() -> bool:
    geteuid = getattr(os, "geteuid", None)
    return geteuid is not None and geteuid() == 0


def enabled() -> bool:
    return bool(parse_uid_range(get_settings().sandbox_uid_range)) and _is_root()


def current() -> SandboxUser | None:
    return _current.get()


def _gid_for(uid: int) -> int:
    try:
        import pwd

        return pwd.getpwuid(uid).pw_gid
    except (ImportError, KeyError):
        return uid


class _Pool:
    def __init__(self) -> None:
        self._uids: list[int] = []
        self._busy: set[int] = set()
        self._cond: asyncio.Condition | None = None

    def _condition(self) -> asyncio.Condition:
        if self._cond is None:
            self._cond = asyncio.Condition()
        return self._cond

    async def acquire(self) -> int:
        uids = parse_uid_range(get_settings().sandbox_uid_range)
        cond = self._condition()
        async with cond:
            while True:
                free = [uid for uid in uids if uid not in self._busy]
                if free:
                    self._busy.add(free[0])
                    return free[0]
                await cond.wait()

    async def release(self, uid: int) -> None:
        cond = self._condition()
        async with cond:
            self._busy.discard(uid)
            cond.notify_all()


_pool = _Pool()


def _uid_has_processes(uid: int, proc_root: str = "/proc") -> bool:
    """Whether a live process runs as `uid`. Zombies do not count: they have
    already exited and run nothing; one whose parent is the worker (an
    opencode it just killed on a timeout, not yet waited for) would
    otherwise look like a survivor (seen on test, 2026-12-09)."""
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return False
    for entry in entries:
        if not entry.isdigit():
            continue
        state = ""
        try:
            with open(os.path.join(proc_root, entry, "status")) as status:
                for line in status:
                    if line.startswith("State:"):
                        state = line.split()[1] if len(line.split()) > 1 else ""
                    elif line.startswith("Uid:"):
                        if uid in {int(part) for part in line.split()[1:]} and state not in ("Z", "X"):
                            return True
                        break
        except (OSError, ValueError):
            continue
    return False


def kill_uid_processes(uid: int, gid: int) -> None:
    """SIGKILLs every process running as `uid`.

    Done from a short-lived helper that itself runs as `uid` and calls
    `kill(-1, SIGKILL)`: the kernel then signals every process that uid may
    signal (all of its own, none of root's) in one call, which a process
    forking in a loop cannot outrun the way it can a /proc scan. Repeated
    until /proc shows none left.
    """
    for _ in range(_REAP_ROUNDS):
        subprocess.run(
            [sys.executable, "-I", "-c", "import os, signal; os.kill(-1, signal.SIGKILL)"],
            user=uid,
            group=gid,
            extra_groups=[],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin"},
            check=False,
        )
        if not _uid_has_processes(uid):
            return
    logger.warning("sandbox_uid_processes_survived_reap", uid=uid)


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def remove_escaping_symlinks(root: str) -> list[str]:
    """Deletes every symlink under `root` whose target resolves outside
    `root`, and returns their paths. Links that stay inside are left alone:
    repositories use them legitimately. `root` itself must not be a link."""
    if os.path.islink(root):
        raise RuntimeError(f"refusing to use {root}: it is a symlink")
    real_root = os.path.realpath(root)
    removed: list[str] = []
    for current_dir, dirs, files in os.walk(root, followlinks=False):
        for name in [*dirs, *files]:
            path = os.path.join(current_dir, name)
            if not os.path.islink(path):
                continue
            if _inside(os.path.realpath(path), real_root):
                continue
            try:
                os.unlink(path)
                removed.append(path)
            except FileNotFoundError:
                pass
    if removed:
        logger.warning("sandbox_escaping_symlinks_removed", root=root, count=len(removed), first=removed[0])
    return removed


def chown_tree(root: str, uid: int, gid: int, mode: int | None = 0o700) -> None:
    """Gives `root` and everything under it to `uid:gid`, never following a
    symlink (`lchown`), and sets `root`'s own mode."""
    if os.path.islink(root):
        raise RuntimeError(f"refusing to chown {root}: it is a symlink")
    os.lchown(root, uid, gid)
    for current_dir, dirs, files in os.walk(root, followlinks=False):
        for name in [*dirs, *files]:
            try:
                os.lchown(os.path.join(current_dir, name), uid, gid)
            except FileNotFoundError:
                pass
    if mode is not None:
        os.chmod(root, mode)


def take_over(path: str, user: SandboxUser) -> None:
    """Makes `path` safe for root to touch and then hands it to `user`."""
    if not os.path.isdir(path):
        return
    remove_escaping_symlinks(path)
    chown_tree(path, user.uid, user.gid)


@asynccontextmanager
async def lease(workspace: str):
    """Runs the caller's block with a uid of its own; yields the
    `SandboxUser`, or None when sandboxing is off."""
    if not enabled():
        yield None
        return
    uid = await _pool.acquire()
    user = SandboxUser(uid=uid, gid=_gid_for(uid), workspace=workspace)
    token = None
    try:
        await asyncio.to_thread(kill_uid_processes, user.uid, user.gid)
        # A step can land on a pod that never saw this request (the
        # workspace is an emptyDir); the re-clone then needs it to exist.
        await asyncio.to_thread(os.makedirs, workspace, 0o700, True)
        await asyncio.to_thread(take_over, workspace, user)
        token = _current.set(user)
        yield user
    finally:
        if token is not None:
            _current.reset(token)
        try:
            await asyncio.to_thread(kill_uid_processes, user.uid, user.gid)
        finally:
            await _pool.release(uid)


async def reap() -> None:
    """Kills whatever the current lease's uid still has running. Called
    after each sandboxed subprocess exits."""
    user = current()
    if user is not None:
        await asyncio.to_thread(kill_uid_processes, user.uid, user.gid)


async def prepare_for_root(path: str | None = None) -> None:
    """Call before root reads or writes inside `path` (default: the
    lease's workspace) after repository code may have run there."""
    user = current()
    if user is None:
        return
    target = path or user.workspace
    await asyncio.to_thread(kill_uid_processes, user.uid, user.gid)
    if os.path.isdir(target):
        await asyncio.to_thread(remove_escaping_symlinks, target)


def adopt(path: str, mode: int | None = 0o700) -> None:
    """Hands a file or tree root just created to the current lease's uid."""
    user = current()
    if user is None or not os.path.lexists(path):
        return
    if os.path.isdir(path) and not os.path.islink(path):
        chown_tree(path, user.uid, user.gid, mode)
    else:
        os.lchown(path, user.uid, user.gid)


def runs_sandboxed(cwd: str | None) -> bool:
    """Whether a command run in `cwd` must run as the lease's uid. Decided on
    the path as written, never on where it resolves: repository code can
    replace `<workspace>/repo` with a link to a directory of its own outside
    the workspace, and resolving it would then run git as root against that
    directory's `.git/config`."""
    user = current()
    if user is None or cwd is None:
        return False
    return _inside(os.path.normpath(os.path.abspath(cwd)), os.path.normpath(os.path.abspath(user.workspace)))


def subprocess_kwargs() -> dict:
    """Extra `create_subprocess_exec` arguments that run the child as the
    current lease's uid, with no supplementary groups; empty without a lease."""
    user = current()
    if user is None:
        return {}
    return {"user": user.uid, "group": user.gid, "extra_groups": [], "umask": _UMASK}


def child_env(env: dict[str, str], home: str | None = None) -> dict[str, str]:
    """`env` without the worker's service credentials. With `home`, also
    points HOME there: a sandboxed process cannot read root's HOME, and git
    treats an unreadable ~/.gitconfig as fatal."""
    cleaned = {k: v for k, v in env.items() if k not in SERVICE_SECRET_ENV}
    if home is not None:
        cleaned["HOME"] = home
    return cleaned
