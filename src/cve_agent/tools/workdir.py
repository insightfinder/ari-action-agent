"""Small deterministic commands run in the checkout."""

import asyncio
import os

from ari_oncall_agent.tools.opencode_cli import SERVICE_SECRET_ENV
from common import subprocess_watch
from common.redaction import redact_secrets

try:
    from common import sandbox_user
except ImportError:  # a branch that does not carry the sandbox users yet (II-25859)
    sandbox_user = None

_GIT_TIMEOUT_SECONDS = 30
_LOCK_TIMEOUT_SECONDS = 600


class CommandTimeout(RuntimeError):
    pass


async def run(
    workdir: str, *args: str, timeout: float, home: str | None = None, env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    """Repository settings (.npmrc, .git/config) steer these commands, so they
    get neither the worker's secrets nor, where sandbox users exist, its uid."""
    child_home = home or (env or {}).get("HOME") or "/nonexistent"
    env = {k: v for k, v in {**os.environ, **(env or {})}.items() if k not in SERVICE_SECRET_ENV}
    if home:
        os.makedirs(home, exist_ok=True)
        env["HOME"] = home
        # A writable module cache, so that cleanup can delete it; and the Go
        # release go.mod asks for when it is newer than the image's.
        env.update(GOFLAGS="-modcacherw", GOTOOLCHAIN="auto")
    sandboxed = bool(sandbox_user and sandbox_user.runs_sandboxed(workdir))
    extra = {}
    if sandboxed:
        if home:
            sandbox_user.adopt(home)
        env = sandbox_user.child_env(env, home=child_home)
        extra = sandbox_user.subprocess_kwargs()
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=workdir, env=env, **extra,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        raise RuntimeError(f"{args[0]} is not installed in this worker image") from None
    try:
        stdout, stderr = await asyncio.wait_for(subprocess_watch.communicate(proc), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise CommandTimeout(f"{' '.join(args[:3])} timed out after {timeout:g}s") from None
    except asyncio.CancelledError:
        proc.kill()
        raise
    finally:
        if sandboxed:
            await sandbox_user.reap()
    return proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")


async def file_at_head(workdir: str, path: str) -> str | None:
    code, out, _ = await run(workdir, "git", "show", f"HEAD:{path}", timeout=_GIT_TIMEOUT_SECONDS)
    return out if code == 0 else None


async def head_subject(workdir: str) -> str:
    _, out, _ = await run(workdir, "git", "log", "-1", "--format=%s", timeout=_GIT_TIMEOUT_SECONDS)
    return out.strip()


async def refresh_lock(workdir: str, folder: str, kind: str) -> str | None:
    """Brings the lock file in line with the edited manifest. Returns the
    error text when the command fails, None when it worked or nothing applies.
    Package scripts are never run."""
    cwd = os.path.join(workdir, folder)
    if kind == "gomod":
        command = ("go", "mod", "tidy")
    elif kind == "npm" and os.path.exists(os.path.join(cwd, "pnpm-lock.yaml")):
        command = ("pnpm", "install", "--lockfile-only", "--ignore-scripts", "--no-frozen-lockfile")
    elif kind == "npm" and os.path.exists(os.path.join(cwd, "package-lock.json")):
        command = ("npm", "install", "--package-lock-only", "--ignore-scripts")
    else:
        return None
    # Beside the checkout, so the tool's cache never shows up as a change.
    home = os.path.join(os.path.dirname(os.path.abspath(workdir)), ".lock-home")
    code, out, err = await run(cwd, *command, timeout=_LOCK_TIMEOUT_SECONDS, home=home)
    if code == 0:
        return None
    return f"`{' '.join(command)}` failed: {redact_secrets((err or out)[-1500:])}"
