"""Clone helper supporting PAT (HTTPS) and SSH-key auth, matching
`RepoConfig` (api/schemas.py). Credentials are used only for this one process
call (a PAT in its environment, see `credential_env`; an SSH key as a temp
file) — never written to disk,
never logged.

`repo.url` is not restricted to a network remote — a local filesystem path
works too (git itself supports it), which matters whenever the source is
provided via a mounted volume rather than fetched from GitHub/GitLab. That
case can surface a real git behavior: git refuses to operate on a repo
whose directory is owned by a different user than the current process
("detected dubious ownership"), which is exactly what happens cloning a
bind-mounted host path in a container running as a different uid.
Confirmed live that this can *only* be worked around via real global git
config (`git config --global --add safe.directory '*'`, baked into the
Dockerfile at image build time) — passing `-c safe.directory=*` on this
command does NOT suppress the check for a local clone's source repo
(tried it; git still refused identically). Nothing to do here in Python —
just don't reach for `-c` if this check ever needs revisiting.
"""

import asyncio
import base64
import os
import tempfile
from urllib.parse import urlsplit, urlunsplit

from common import sandbox_user, subprocess_watch
from common.redaction import redact_secrets
from common.settings import get_settings


# Every git call here is a short, bounded operation — the slowest, `clone`
# of a large monorepo, is seconds to a couple of minutes. None of them has
# any business running for twenty minutes.
#
# They used to, though. Confirmed live on the test cluster: a
# `generate_change` run had opencode finish normally in 121s, then sat in
# `diff`'s `proc.communicate()` for a further 18 minutes until Temporal's
# 20-minute activity timeout cancelled it:
#
#   File "ari_oncall_agent/capabilities/generate_change.py", line 164, in run
#     diff = await git_diff(ctx.repo_dir)
#   File "ari_oncall_agent/tools/git_ops.py", line 132, in diff
#     stdout, stderr = await proc.communicate()
#   File "asyncio/base_subprocess.py", line 230, in _wait
#     return await waiter
#   asyncio.exceptions.CancelledError: Activity cancelled
#
# `communicate()` had already drained both pipes and was waiting on process
# exit; no git process was left in the container by the time it was
# inspected. The retry ran the identical command in the identical sandbox
# in under a second, so this is a race, not anything about the repo or the
# command. Whatever the underlying cause (a lost SIGCHLD under the worker's
# asyncio+threads mix is the leading suspect, unproven), an unbounded wait
# turns it into a 20-minute stall that the pipeline reports as nothing at
# all — `generate_change` has no `on_failure` policy, so two such attempts
# just fail the incident silently.
#
# A bound converts that into a fast, named failure the existing retry can
# act on. Generous on purpose: this is a deadlock guard, not a performance
# budget, and must never fire on a legitimately slow clone.
# Two tiers, because one number cannot serve both ends of this range.
# `clone` of a large monorepo is legitimately minutes; everything else is
# sub-second in practice (measured on InfrastructureCore: `diff` and
# `changed_files` both well under 1s). A single generous value would have
# left the observed `diff` stall costing five minutes instead of twenty —
# better, but still five minutes of nothing for an operation that has
# never taken more than a second.
#
# Still far above any real duration: this is a deadlock guard, and a guard
# that fires on healthy work is worse than no guard, because it turns a
# slow-but-fine run into a failed one.
# Three tiers, not two. `push` is the one non-clone command here that
# talks to the network, and it was sharing the 30s local-operation tier
# with `diff`/`add`/`commit`. Confirmed live (prod, 2026-10-08): three
# concurrent runs against ECommerce-Demo-APIServer all lost the
# deterministic publish path and fell through to the opencode + GitHub MCP
# fallback, which let the LLM invent branch names — two of them then
# reported the same pull request, one having silently *updated* the
# other's PR instead of opening its own. `git diff timed out after 30s`
# appears in the same worker log window, so 30s was demonstrably not
# enough headroom on that pod under concurrency, and a push to GitHub has
# strictly less business being held to a local-filesystem budget.
#
# Same principle as the two tiers below it: a deadlock guard, not a
# performance budget. A real push of a one-commit branch is well under a
# second; 120s is far above any healthy duration while still being a
# fraction of the step's own timeout.
_CLONE_TIMEOUT_SECONDS = float(os.getenv("GIT_CLONE_TIMEOUT_SECONDS", "600"))
_NETWORK_TIMEOUT_SECONDS = float(os.getenv("GIT_NETWORK_TIMEOUT_SECONDS", "120"))
_DEFAULT_TIMEOUT_SECONDS = float(os.getenv("GIT_SUBPROCESS_TIMEOUT_SECONDS", "30"))


# Prepended to every git command that runs in a step's checkout. That
# checkout's `.git/config` and hooks are repository-controlled once verify has
# run its build there, and git executes several of those settings itself
# (hooks on commit and push, `core.fsmonitor` on almost any command). The
# command already runs as the step's sandbox uid, so this is not what keeps
# root safe; it keeps the push, which carries the PAT on its command line,
# from handing control to a hook.
_CHECKOUT_GIT_OVERRIDES = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


async def _spawn_git(*args: str, cwd: str | None = None, env: dict | None = None, stdout=asyncio.subprocess.PIPE,
                     stderr=asyncio.subprocess.PIPE):
    """Starts `git <args>`. In a step's checkout under a sandbox lease
    (common/sandbox_user.py) it runs as that lease's uid, without the
    worker's service secrets and with a HOME it can read; anywhere else
    (the repo-cache mirror) as the worker, unchanged."""
    if not sandbox_user.runs_sandboxed(cwd):
        return await asyncio.create_subprocess_exec("git", *args, cwd=cwd, env=env, stdout=stdout, stderr=stderr)
    proc = await asyncio.create_subprocess_exec(
        "git", *_CHECKOUT_GIT_OVERRIDES, *args,
        cwd=cwd,
        env=sandbox_user.child_env(env if env is not None else os.environ.copy(), home="/nonexistent"),
        stdout=stdout,
        stderr=stderr,
        **sandbox_user.subprocess_kwargs(),
    )
    proc.ari_sandboxed = True
    return proc


async def _communicate(proc, what: str, timeout: float | None = None):
    """`proc.communicate()` with a deadline; kills the child and raises on
    expiry. A sandboxed git's uid is reaped afterwards either way: a
    repository-controlled setting may have started something that outlives
    git itself."""
    try:
        return await _communicate_within(proc, what, timeout)
    finally:
        if getattr(proc, "ari_sandboxed", False):
            await sandbox_user.reap()


async def _communicate_within(proc, what: str, timeout: float | None):
    try:
        return await asyncio.wait_for(
            subprocess_watch.communicate(proc), timeout=timeout or _DEFAULT_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        # Don't leave the child behind holding the sandbox: attempts of one
        # request share a workspace directory (sandbox is keyed by
        # request_id alone), so a survivor could still be writing to the
        # tree the retry is about to read.
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        raise RuntimeError(
            f"{what} timed out after {timeout or _DEFAULT_TIMEOUT_SECONDS:g}s "
            f"(pid {proc.pid}) and was killed"
        ) from None


def _stderr_text(stderr: bytes) -> str:
    """A failed git command's stderr, safe to put in an exception: git can
    echo the remote URL it was given (e.g. `fatal: unable to access
    'https://x-access-token:<pat>@github.com/...'`), and that message
    travels into the step's failure reason, Temporal's history and the
    caller's reply."""
    return redact_secrets(stderr.decode(errors="replace"))


def credential_env(repo_config: dict, env: dict[str, str]) -> dict[str, str]:
    """`env` plus the request's PAT as an `http.extraHeader`, passed through
    git's environment-only config (`GIT_CONFIG_COUNT` / `GIT_CONFIG_KEY_n` /
    `GIT_CONFIG_VALUE_n`) so the URL on the command line stays plain.

    Why not `authed_url`: a command line is world-readable in
    `/proc/<pid>/cmdline` (the worker's /proc is mounted without hidepid),
    so `git fetch https://x-access-token:<pat>@...` handed the PAT to every
    process in the container, including another tenant's build running as
    a different sandbox uid at the same time. A process's environment is
    readable only by its own uid (verified on test, 2026-12-09: a sandbox
    uid read pid 1's cmdline but was refused its environ). II-25859.

    Same credential, same user name (`x-access-token`) as the URL form, so
    GitHub and GitLab accept it the same way."""
    if not repo_config.get("pat"):
        return env
    token = base64.b64encode(f"x-access-token:{repo_config['pat']}".encode()).decode()
    result = dict(env)
    index = int(result.get("GIT_CONFIG_COUNT") or 0)
    result[f"GIT_CONFIG_KEY_{index}"] = "http.extraHeader"
    result[f"GIT_CONFIG_VALUE_{index}"] = f"Authorization: Basic {token}"
    result["GIT_CONFIG_COUNT"] = str(index + 1)
    return result


def authed_url(url: str, repo_config: dict) -> str:
    """Builds a PAT-embedded clone/remote URL when `repo_config` has one;
    otherwise returns `url` unchanged. Shared by `clone()`/`push()` here and
    by `tools/repo_cache.py`, which needs the identical transform to fetch
    the mirror cache. Only ever passed on the one command that needs it,
    never persisted as a remote (see `set_origin`)."""
    if not repo_config.get("pat"):
        return url
    parts = urlsplit(url)
    authed_netloc = f"x-access-token:{repo_config['pat']}@{parts.netloc}"
    return urlunsplit((parts.scheme, authed_netloc, parts.path, parts.query, parts.fragment))


async def clone(repo_config: dict, workspace: str) -> str:
    """Clones `repo_config['url']` into `<workspace>/repo`, as the worker
    itself (root): the source is either the trusted repo-cache mirror or the
    remote, and nothing in the new checkout has run yet.

    `--no-hardlinks` matters for the mirror case. A local clone otherwise
    hardlinks the mirror's object files into the checkout, and the checkout
    is then handed to the step's sandbox uid (repo_cache.py): that chown
    would give the uid the mirror's own objects too, the same inodes, which
    every other tenant's later clone reads (II-25859).

    An SSH key, when one is used, is written next to the checkout only for
    the duration of the clone."""
    url = repo_config["url"]
    ref = repo_config.get("ref", "main")
    dest = os.path.join(workspace, "repo")

    env = os.environ.copy()
    key_path = None
    if repo_config.get("pat"):
        env = credential_env(repo_config, env)
    elif repo_config.get("ssh_key"):
        key_path = _write_ssh_key(workspace, repo_config["ssh_key"])
        env["GIT_SSH_COMMAND"] = _ssh_command(key_path)

    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "clone", "--no-hardlinks", "--depth", "1", "--branch", ref, url, dest,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await _communicate(proc, "git clone", timeout=_CLONE_TIMEOUT_SECONDS)
    finally:
        if key_path:
            _remove_quietly(key_path)
    if proc.returncode != 0:
        raise RuntimeError(f"git clone failed: {_stderr_text(stderr)}")
    return dest


def _write_ssh_key(directory: str, key: str) -> str:
    """A 0600 file holding `key`, created with O_EXCL (so never through a
    link someone left in `directory`), owned by the current sandbox uid
    when there is one so that uid's ssh can read it."""
    fd, path = tempfile.mkstemp(prefix=".ari-deploy-key-", dir=directory)
    with os.fdopen(fd, "w") as f:
        f.write(key)
    os.chmod(path, 0o600)
    sandbox_user.adopt(path)
    return path


def _ssh_command(key_path: str) -> str:
    # UserKnownHostsFile: a sandbox uid has no writable ~/.ssh to record
    # the host key in, and StrictHostKeyChecking=no already accepts it.
    return f"ssh -i {key_path} -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


async def default_branch(cache_dir: str) -> str:
    """The remote's actual default branch (e.g. "main" vs "master" vs
    something else entirely), read from a local `--mirror` cache rather
    than assumed. A `--mirror` clone mirrors the remote's `HEAD` symref
    verbatim at clone time, so `git symbolic-ref` here reports exactly what
    the remote considers its default branch — no guessing, no hardcoded
    fallback string."""
    proc = await _spawn_git(
        "symbolic-ref", "--short", "HEAD",
        cwd=cache_dir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await _communicate(proc, "git default branch")
    if proc.returncode != 0:
        raise RuntimeError(f"git symbolic-ref failed: {_stderr_text(stderr)}")
    return stdout.decode().strip()


async def branch_exists(cache_dir: str, branch: str) -> bool:
    """Whether `branch` actually exists in this `--mirror` cache — checked
    *before* attempting to clone an explicitly-given `ref`, so a wrong
    guess (e.g. the planner assuming "main" for a repo whose real default
    branch is "dev") is caught proactively (no failed clone attempt, no
    fragile matching on git's own error text) rather than reactively."""
    proc = await _spawn_git(
        "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}",
        cwd=cache_dir,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await subprocess_watch.wait(proc)
    return proc.returncode == 0


async def set_origin(workdir: str, repo_config: dict) -> None:
    """Re-points `origin` at the real upstream URL. Used after cloning from
    the local repo cache — that clone's `origin` initially points at the
    cache directory, not the real remote, which would be wrong for anything
    (a tool, or opencode itself poking around) that inspects `git remote -v`
    expecting to see the actual upstream.

    Always the plain URL, never the PAT-embedded one: this clone's
    `.git/config` sits in the working tree the opencode agents read and run
    shell commands in, so a credential stored there is a credential handed
    to the LLM. `push()` supplies the credential in git's environment
    instead (`credential_env`), the same way `tools/repo_cache.py` fetches the mirror."""
    url = repo_config["url"]
    proc = await _spawn_git(
        "remote", "set-url", "origin", url,
        cwd=workdir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await _communicate(proc, "git set origin")
    if proc.returncode != 0:
        raise RuntimeError(f"git remote set-url failed: {_stderr_text(stderr)}")


async def diff(workdir: str) -> str:
    """Working-tree diff (tracked file changes opencode made, staged or
    not) — used for the PR body / audit trail. Deliberately not sourced
    from opencode's own output: git is authoritative on what actually
    changed on disk, regardless of how opencode's event stream describes it.
    """
    proc = await _spawn_git(
        "diff", "HEAD",
        cwd=workdir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await _communicate(proc, "git diff")
    if proc.returncode != 0:
        raise RuntimeError(f"git diff failed: {_stderr_text(stderr)}")
    return stdout.decode(errors="replace")


async def add(workdir: str, files: list[str]) -> None:
    """Stages exactly `files` — never `-A`/`.` (see publish_pr.py's own
    instruction text for why: other steps, e.g. verify, can leave scratch
    files behind in the working tree that must never end up in a PR)."""
    proc = await _spawn_git(
        "add", "--", *files,
        cwd=workdir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await _communicate(proc, "git add")
    if proc.returncode != 0:
        raise RuntimeError(f"git add failed: {_stderr_text(stderr)}")


async def commit(workdir: str, title: str, body: str = "") -> None:
    """A fixed, generic author identity — this commit is ARI's, not any
    individual's, same reasoning as opencode's own agents never being
    asked to impersonate a person."""
    settings = get_settings()
    args = [
        "git", "-c", f"user.email={settings.commit_author_email}", "-c", f"user.name={settings.commit_author_name}",
        "commit", "-m", title,
    ]
    if body:
        args += ["-m", body]
    proc = await _spawn_git(
        *args[1:],
        cwd=workdir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await _communicate(proc, "git commit")
    if proc.returncode != 0:
        raise RuntimeError(f"git commit failed: {_stderr_text(stderr)}")


async def push(workdir: str, repo_config: dict, branch: str) -> None:
    """Pushes the current HEAD to a *new* remote branch (`branch`) —
    `HEAD:refs/heads/<branch>` creates that branch on the remote from
    whatever's currently checked out locally (e.g. still "main"), without
    needing to rename or check out a local branch first, and without
    touching the real main/master on the remote."""
    url = repo_config["url"]
    env = credential_env(repo_config, os.environ.copy())
    key_path = None
    if not repo_config.get("pat") and repo_config.get("ssh_key"):
        # Beside the checkout, not in it (where it would show up as an
        # untracked file), and only for the duration of the push.
        key_path = _write_ssh_key(os.path.dirname(os.path.abspath(workdir)), repo_config["ssh_key"])
        env["GIT_SSH_COMMAND"] = _ssh_command(key_path)

    try:
        proc = await _spawn_git(
            "push", url, f"HEAD:refs/heads/{branch}",
            cwd=workdir,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await _communicate(proc, "git push", timeout=_NETWORK_TIMEOUT_SECONDS)
    finally:
        if key_path:
            _remove_quietly(key_path)
    if proc.returncode != 0:
        raise RuntimeError(f"git push failed: {_stderr_text(stderr)}")


async def untracked_files(workdir: str) -> list[str]:
    """Paths git does not track yet, honouring .gitignore and
    `.git/info/exclude` (the per-request opencode.json this agent writes is
    not in the working tree at all — see tools/opencode_cli.py).

    Exists for `generate_change` to tell a file opencode just created apart
    from one that was already lying around: it snapshots this before the
    opencode call and again after, and only the difference is part of the
    change. Confirmed live why that is needed (test, 2026-10-09) — see
    `intent_to_add` below.
    """
    proc = await _spawn_git(
        "ls-files", "--others", "--exclude-standard",
        cwd=workdir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await _communicate(proc, "git untracked files")
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-files --others failed: {_stderr_text(stderr)}")
    return [line for line in stdout.decode(errors="replace").splitlines() if line.strip()]


async def intent_to_add(workdir: str, files: list[str]) -> None:
    """`git add -N` ("intent to add") for brand-new files, so the two
    functions around this one can see them at all.

    Both `diff` and `changed_files` below ask git for changes against HEAD,
    which by definition never includes an untracked file. That made every
    change whose whole content is a NEW file completely invisible:
    `changed_files` came back empty and `diff` came back blank, however
    much opencode had actually written.

    Confirmed live (test, 2026-10-09, workflow 979a2b0e against
    OnCall-ARI-InfraCore-testing@dev): asked for a CONTRIBUTING.md that
    the repository did not have, opencode called `write` (tool trace:
    read 2, glob 1, grep 1, write 1), the file was created — and the
    pipeline reported that the working tree was unmodified. The retry
    called `edit` on that same still-untracked file and reported the same
    thing. Before generate_change's empty-tree guard existed this surfaced
    one step later and just as wrongly, as `plan_pr`'s "generate_change
    reported no changed files to publish", after paying for a full verify
    run first. Either way: this agent could not ship "add a new file",
    which is a large share of real fixes (a new test, a new module, a new
    config).

    `-N` stages the path with an empty blob and no content, so `git diff
    HEAD` renders the whole file as additions. That matters beyond the
    file list: `propose_pr`'s `key_hunks()` reads that diff, so without
    this a human would be approving a new file whose contents the approval
    email never showed them.
    """
    if not files:
        return
    proc = await _spawn_git(
        "add", "-N", "--", *files,
        cwd=workdir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await _communicate(proc, "git intent-to-add")
    if proc.returncode != 0:
        raise RuntimeError(f"git add -N failed: {_stderr_text(stderr)}")


async def changed_files(workdir: str) -> list[str]:
    """Names of files generate_change actually modified (tracked files only,
    relative to HEAD). Used to scope publish_pr's staging to exactly this —
    live testing showed the verify agent can leave scratch files behind
    (e.g. a throwaway test script, __pycache__) despite being asked to
    clean up after itself; those are untracked and this list won't include
    them, so publish_pr never has to trust a blanket `git add -A`."""
    proc = await _spawn_git(
        "diff", "--name-only", "HEAD",
        cwd=workdir,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await _communicate(proc, "git changed files")
    if proc.returncode != 0:
        raise RuntimeError(f"git diff --name-only failed: {_stderr_text(stderr)}")
    return [line for line in stdout.decode(errors="replace").splitlines() if line.strip()]
