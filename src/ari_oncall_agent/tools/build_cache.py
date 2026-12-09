"""Shared, persistent HOME for `verify`'s build/test subprocesses only
(mvn/go/npm, invoked via opencode's bash tool — see tools/opencode_cli.py
and settings.build_cache_root for why this exists and why it's scoped to
`verify` alone).

Needs a different lock shape than repo_cache.py's: every immediate child
here (`.m2`, `go`, `.npm`, ...) is one build tool's own shared cache
directory, not an independent per-repo unit a caller locks by name — so
there's no natural per-entry lock to reuse. Instead this is a classic
reader/writer lock over the whole root, one file:
  - a `verify` run holds it `LOCK_SH` (shared — many readers/writers of
    the actual cache contents can run at once, matching Maven/Go/npm's
    own concurrent-access design) for the duration of its opencode call.
  - eviction (common/cache_gc.py) only ever attempts `LOCK_EX | LOCK_NB` —
    non-blocking, so it either runs while genuinely idle (no verify in
    flight) or skips this round entirely. It never blocks a verify run,
    and a verify run never blocks waiting on a slow eviction sweep either
    (the sweep is a handful of `shutil.rmtree` calls, not network I/O).
"""

import asyncio
import fcntl
import hashlib
import os
from contextlib import asynccontextmanager

from common import sandbox_user
from common.cache_gc import evict_lru_children_if_low_on_space
from common.settings import get_settings

_LOCK_NAME = ".build-cache.lock"


def repo_cache_dir_name(repo_url: str) -> str:
    return "repo-" + hashlib.sha256(repo_url.encode()).hexdigest()[:20]


@asynccontextmanager
async def reserve_build_cache_home(repo_url: str = ""):
    """Runs an opportunistic eviction sweep, then yields the HOME for one
    verify run, held under a shared lock for the duration of the caller's
    block — guarantees eviction can never delete anything out from under
    an in-flight verify run.

    With a `repo_url` that HOME is a directory of its own for that
    repository, `<root>/repo-<hash>` (II-25859). One directory shared by
    every repository let one tenant's build plant a modified artifact in
    `.m2`/`.npm` that another tenant's later build would run; now a build
    can only reach the cache of the repository it was given. Under a
    sandbox lease the directory is cleaned of escaping links and handed to
    the lease's uid (0700) first, so no other uid can read or change it.
    Eviction keeps working unchanged: each repository's directory is one
    of the root's immediate children."""
    settings = get_settings()
    root = settings.build_cache_root
    os.makedirs(root, exist_ok=True)
    lock_path = os.path.join(root, _LOCK_NAME)
    home = os.path.join(root, repo_cache_dir_name(repo_url)) if repo_url else root

    await asyncio.to_thread(
        evict_lru_children_if_low_on_space,
        root,
        lock_path,
        low_water=settings.cache_evict_low_water,
        high_water=settings.cache_evict_high_water,
    )

    lock_file = open(lock_path, "a+")
    try:
        await asyncio.to_thread(fcntl.flock, lock_file, fcntl.LOCK_SH)
        try:
            os.makedirs(home, exist_ok=True)
            user = sandbox_user.current()
            if user is not None and home != root:
                # The root itself stays root's: a sandbox uid may pass
                # through it to its own repository's directory, nothing more.
                os.chmod(root, 0o711)
                await asyncio.to_thread(sandbox_user.take_over, home, user)
            yield home
        finally:
            await asyncio.to_thread(fcntl.flock, lock_file, fcntl.LOCK_UN)
    finally:
        lock_file.close()
