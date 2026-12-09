"""Per-request ephemeral workspace management. One sandbox directory per
request_id; a failing/hung request can't corrupt another's state because
they never share a directory."""

import os
import shutil
from pathlib import Path

from common import sandbox_user
from common.settings import get_settings


def create_workspace(request_id: str) -> str:
    root = Path(get_settings().sandbox_root)
    workspace = root / request_id
    workspace.mkdir(parents=True, exist_ok=True)
    if sandbox_user.enabled():
        # Each step's uid may enter its own workspace but not list the
        # root, so it cannot find another request's directory; the
        # workspace itself is handed to that uid, 0700, by
        # sandbox_user.lease.
        os.chmod(root, 0o711)
        os.chmod(workspace, 0o700)
    return str(workspace)


def cleanup_workspace(request_id: str) -> None:
    root = Path(get_settings().sandbox_root)
    workspace = root / request_id
    shutil.rmtree(workspace, ignore_errors=True)
