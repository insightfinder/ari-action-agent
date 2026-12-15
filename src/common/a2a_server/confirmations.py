"""A confirmation is used once.

`confirm_pending_action {id}` is accepted from a caller with an API key (auth.py). Once accepted, the pending
action is recorded as consumed in the task's metadata (the task store, so it outlives this process when the store
is a `FileTaskStore`) before the change starts, and is not run a second time.
"""

import time
from datetime import datetime, timezone

from google.protobuf import json_format

# Task metadata keys that record a consumed confirmation start with this.
CONSUMED_PREFIX = "approval_consumed:"


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def consumed_marker(pending_action_id: str) -> dict:
    """What records a confirmation as used: the pending action and when."""
    return {CONSUMED_PREFIX + pending_action_id: {"pending_action_id": pending_action_id, "consumed_at": _iso(time.time())}}


# The fixed text of a task whose confirmation was recorded as used but whose workflow run was never started.
NOT_STARTED = (
    "This confirmation was recorded as used, but the change it confirmed was never started, so nothing was changed. "
    "Ask again and a fresh proposal is made."
)


def last_confirmed_action_id(task) -> str | None:
    """The id of the latest pending action of `task` (an a2a Task) that is recorded as used: the last artifact, in
    publication order, whose data id has a consumed marker. None when no confirmation is on record."""
    metadata = json_format.MessageToDict(task.metadata)
    found = None
    for artifact in task.artifacts:
        for part in artifact.parts:
            if part.HasField("data"):
                action_id = json_format.MessageToDict(part.data).get("id")
                if isinstance(action_id, str) and CONSUMED_PREFIX + action_id in metadata:
                    found = action_id
    return found


def consumed_at(task, pending_action_id: str) -> float | None:
    """When the marker of `pending_action_id` was written, as a POSIX timestamp; None when it has no readable time."""
    marker = json_format.MessageToDict(task.metadata).get(CONSUMED_PREFIX + pending_action_id)
    try:
        return datetime.fromisoformat(marker["consumed_at"]).timestamp()
    except (TypeError, KeyError, ValueError):
        return None


def confirmation_never_started(task, latest_result) -> bool:
    """Whether the latest confirmation recorded on `task` never got its workflow run: the latest run of the task's
    workflow is still the one that proposed the confirmed action (its result pauses on a proposal with that id)."""
    action_id = last_confirmed_action_id(task)
    if action_id is None or not isinstance(latest_result, dict) or latest_result.get("status") != "needs_approval":
        return False
    return any(isinstance(value, dict) and value.get("id") == action_id for value in latest_result.values())
