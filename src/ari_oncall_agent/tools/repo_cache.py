"""Per-worker local mirror cache for target repos, so multiple requests
against the same repo don't each pay for a full fresh clone (time,
bandwidth, disk). One `git clone --mirror` per unique repo URL, kept
current with a `git fetch` immediately before every use — "latest every
time," not just on first use. Each request then gets its own independent
working copy via a plain local clone FROM that cache (see
`capabilities/clone_repo.py`), never touching the cache's own working
tree — so concurrent requests against the same repo can edit
independently without interfering, and one request's failure/half-applied
patch can never corrupt what another request sees.

Scope/limits, documented rather than silently assumed:
- This cache lives on whichever worker process/host handles the request.
  A single worker replica benefits fully; multiple replicas each keep
  their own independent cache unless `REPO_CACHE_ROOT` is a shared volume
  mounted at the same path on every replica.
- Locking is two-layered: an in-process `asyncio.Lock` (covers concurrent
  activities inside one worker process) plus a real `fcntl.flock` (covers
  multiple worker OS processes sharing the same cache root on one host).
  Neither covers multiple hosts without a shared filesystem that itself
  supports fcntl-style locking (most network filesystems used for this,
  e.g. NFS, do).
- **The lock covers the local clone-from-cache too, not just the fetch.**
  Confirmed live as a real bug, not a theoretical one: with the lock held
  only for the fetch (the original version of this module), one request's
  local `git clone` reading from the mirror could still be mid-copy when a
  second concurrent request's `git fetch --prune` on that same mirror
  deleted/repacked the exact pack file the first was reading —
  `fatal: failed to copy file to '.../pack-<hash>.pack': No such file or
  directory`. `ensure_cache_and_clone()` below holds one lock acquisition
  across the fetch-or-create step *and* the subsequent local clone (and,
  when no `ref` is given, the default-branch lookup in between), so a
  concurrent fetch can never run while another request is still reading.
  This fully serializes same-repo requests through that (typically short)
  window rather than letting reads and writes interleave — a deliberate
  correctness-over-throughput trade-off; requests against *different*
  repos are unaffected (they use different lock keys).
- LRU eviction (`common/cache_gc.py`, called from `ensure_cache`/
  `ensure_cache_and_clone` before this repo's own lock is taken): when the
  PVC backing this cache root is low on free space, the least-recently-used
  *other* repos' mirrors are deleted first, skipping any currently locked
  (in-flight fetch/clone). Opportunistic, not a guarantee — a sweep that
  finds every other entry busy evicts nothing that round.
- Never persists a caller's credential to disk: the initial mirror clone
  and every later fetch get the credential in git's environment
  (`git_ops.credential_env`; never stored, never on a command line), and the cache's persisted `origin` remote is
  scrubbed back to the plain URL immediately after the initial clone — a
  later request's cache *read* (the local clone into its own sandbox)
  needs no credential at all, since it's a plain local filesystem clone.
  An SSH deploy key, if used, is written to a throwaway temp file for the
  duration of one fetch and deleted immediately after, success or failure.
"""

import asyncio
import fcntl
import hashlib
import os
import subprocess
import tempfile
from contextlib import asynccontextmanager

from common import sandbox_user
from common.cache_gc import evict_lru_entries_if_low_on_space
from common.redaction import redact_secrets
from common.settings import get_settings
from .git_ops import authed_url  # noqa: F401  (kept for callers and tests)
from .git_ops import credential_env
from .git_ops import branch_exists as git_branch_exists
from .git_ops import clone as git_clone
from .git_ops import default_branch as git_default_branch

_inprocess_locks: dict[str, asyncio.Lock] = {}


def _cache_key(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:20]


def _run(args: list[str], cwd: str | None = None, env: dict | None = None) -> None:
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        # Both halves redacted: `args` can carry the PAT-embedded fetch URL
        # (`git fetch https://x-access-token:<pat>@...`), and git echoes that
        # URL back in its own error text.
        raise RuntimeError(redact_secrets(f"{' '.join(args[:3])} failed: {result.stderr}"))


def _get_inprocess_lock(key: str) -> asyncio.Lock:
    lock = _inprocess_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _inprocess_locks[key] = lock
    return lock


def _sync_refresh_cache(repo_config: dict, cache_root: str) -> str:
    """Creates or fetches this repo's local mirror and returns its path.
    Does no locking of its own — every caller is responsible for holding
    this repo's lock (`_locked_cache_dir` below) for the duration of this
    call, since it mutates the mirror on disk."""
    plain_url = repo_config["url"]
    key = _cache_key(plain_url)
    cache_dir = os.path.join(cache_root, key)
    os.makedirs(cache_root, exist_ok=True)

    env = os.environ.copy()
    deploy_key_path = None
    if repo_config.get("ssh_key"):
        fd, deploy_key_path = tempfile.mkstemp(prefix="ari-repo-cache-key-")
        with os.fdopen(fd, "w") as f:
            f.write(repo_config["ssh_key"])
        os.chmod(deploy_key_path, 0o600)
        env["GIT_SSH_COMMAND"] = f"ssh -i {deploy_key_path} -o StrictHostKeyChecking=no"

    try:
        # The PAT travels in git's environment, never in the URL: a command
        # line is readable by every process in the container, including
        # another tenant's sandboxed build (git_ops.credential_env, II-25859).
        env = credential_env(repo_config, env)
        if not os.path.isdir(cache_dir):
            _run(["git", "clone", "--mirror", plain_url, cache_dir], env=env)
            # Keeps the persisted origin the plain URL even if a credential
            # ever reaches it another way.
            _run(["git", "remote", "set-url", "origin", plain_url], cwd=cache_dir)
        else:
            _run(["git", "fetch", plain_url, "+refs/*:refs/*", "--prune"], cwd=cache_dir, env=env)
    finally:
        if deploy_key_path:
            os.remove(deploy_key_path)

    return cache_dir


@asynccontextmanager
async def _locked_cache_dir(url: str):
    """Holds this repo's lock (in-process + `fcntl`) for the duration of
    the caller's block. One acquisition per call site — never nest two
    calls to this for the same `url` in the same task, since
    `asyncio.Lock` isn't reentrant and a second acquire would deadlock
    against itself."""
    cache_root = get_settings().repo_cache_root
    key = _cache_key(url)
    os.makedirs(cache_root, exist_ok=True)
    if sandbox_user.enabled():
        # Every repository's mirror lives under this root. Only root (the
        # worker) reads it; a step's sandbox uid gets its own clone, never
        # the mirrors (II-25859).
        os.chmod(cache_root, 0o700)
    lock_path = os.path.join(cache_root, key) + ".lock"

    async with _get_inprocess_lock(key):
        lock_file = open(lock_path, "w")
        try:
            await asyncio.to_thread(fcntl.flock, lock_file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                await asyncio.to_thread(fcntl.flock, lock_file, fcntl.LOCK_UN)
        finally:
            lock_file.close()


async def _evict_if_needed(cache_root: str) -> None:
    """Opportunistic LRU sweep of *other* repos' mirrors, run before this
    repo's own lock is taken — see common/cache_gc.py. The PVC backing
    `cache_root` is deliberately small (5Gi) relative to what a growing
    set of distinct repos can cache, so this isn't an edge case, it's
    expected to run regularly. A repo it can't evict (busy right now, or
    genuinely nothing to free) just means this call proceeds to clone/fetch
    on whatever space remains, same as before this existed."""
    settings = get_settings()
    await asyncio.to_thread(
        evict_lru_entries_if_low_on_space,
        cache_root,
        low_water=settings.cache_evict_low_water,
        high_water=settings.cache_evict_high_water,
    )


async def ensure_cache(repo_config: dict) -> str:
    """Ensures a local mirror cache for `repo_config['url']` exists and is
    freshly fetched, then returns the cache directory path. Safe to call
    concurrently for the same or different repos — same-repo callers
    serialize on that repo's lock; different repos proceed independently.

    Only refreshes the mirror — does not itself protect a *subsequent*
    read of the returned directory from a later concurrent caller's
    refresh. Capabilities that also need to read from the cache right
    after (i.e. `clone_repo`) should use `ensure_cache_and_clone` instead,
    which holds the lock across both steps.
    """
    cache_root = get_settings().repo_cache_root
    await _evict_if_needed(cache_root)
    async with _locked_cache_dir(repo_config["url"]):
        return await asyncio.to_thread(_sync_refresh_cache, repo_config, cache_root)


async def ensure_cache_and_clone(repo_config: dict, ref: str | None, workspace: str) -> tuple[str, str]:
    """Refreshes this repo's mirror cache and clones from it into
    `workspace` (matching `git_ops.clone`'s own convention, this creates
    `workspace/repo`), all under one held lock — so a concurrent request's
    cache refresh can never delete/repack a pack file this clone is still
    reading (see the module docstring for the real failure this fixes).
    Returns `(cloned_path, resolved_ref)`.

    Resolves the remote's actual default branch — dynamically, whatever it
    actually is (`main`/`master`/`dev`/anything), never a hardcoded guess —
    whenever `ref` is None, *or* whenever `ref` was given but doesn't
    actually exist on this remote. That second case is confirmed live, not
    theoretical: the planner's own step params (not this function's own
    resolution) guessed `ref="main"` for a repo whose real default branch
    is `"master"`, despite the prompt never naming a branch at all —
    prompt guidance alone isn't reliable enough to prevent that (same
    lesson as `clone_repo`/`publish_pr` elsewhere in this codebase).
    Checked with `git_branch_exists` *before* attempting the clone (not by
    reacting to a failed one) — one clone attempt either way, and no
    fragile matching on git's own error text.
    """
    cache_root = get_settings().repo_cache_root
    await _evict_if_needed(cache_root)
    async with _locked_cache_dir(repo_config["url"]):
        cache_dir = await asyncio.to_thread(_sync_refresh_cache, repo_config, cache_root)
        resolved_ref = ref
        if resolved_ref is None or not await git_branch_exists(cache_dir, resolved_ref):
            resolved_ref = await git_default_branch(cache_dir)
        cloned_path = await git_clone({"url": cache_dir, "ref": resolved_ref}, workspace)
    # Cloned by root from the trusted mirror; from here on it is the
    # step's sandbox uid that reads and runs it.
    await asyncio.to_thread(sandbox_user.adopt, cloned_path)
    return cloned_path, resolved_ref
